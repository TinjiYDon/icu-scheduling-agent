"""Group movement caps, proactive matched admission and conditional deferral."""
from collections import Counter
from dataclasses import dataclass
from statistics import mean
from time import perf_counter

from balanced_roster_solver import solve_balanced
from churn_roster_solver import fixed_exposure, solve_fixed_roster
from clinical_los_policy import ClinicalConfig, ClinicalRosterPolicy, clinical_admission_cost, clinical_paths
from evaluation import check_assignment, state_rows
from multistage_policy import mean_value, one_period, safeguarded, visible_features
from multistage_policy_v2 import legacy_waiting_cost, waiting_policy


@dataclass(frozen=True)
class BalancedConfig:
    epsilon: int = 100
    cost_mode: str = "risk"
    deferral_bp: int = 0
    release_min: float = .2
    confirm: bool = False


def group_period(rows, zones, previous, assignment):
    by_id = {r["pid"]:r for r in rows}
    result = Counter()
    for p,b in assignment.items():
        r = by_id[p]
        groups = ("high" if r["score"]>=4 else "lower",
                  "protected" if max(r["score"],r["initial_score"])>=4 else "ordinary")
        for g in groups:
            result[g+"_occupied"] += 1
            result[g+"_matched"] += int(zones[b]==r["zone"])
            result[g+"_moves"] += int(p in previous and previous[p]!=b)
    return result


def forecast_balance(plan, rows, zones, prev, M, admitted, tick, arrivals, paths, guard, prior_regret,
                     prior_low, prior_score, pressure, design, prior_forecast):
    """Evaluate paired future scenarios using the old nonanticipating continuation."""
    values=[]
    f=check_assignment(rows,zones,prev,M,plan)
    for path in paths:
        a={**admitted,**{p:tick for p in plan if p not in prev}}
        current_plan=dict(plan)
        total=one_period(rows,zones,prev,plan,pressure)
        groups=group_period(rows,zones,prev,plan)
        policy=waiting_policy(pressure,guard["cumulative_occupied"],
                              prior_regret+max(0,f[4]-guard["minimum_mismatch"]),
                              prior_low+guard["n_low_ref"],prior_score+(guard["priority_optimum"]-f[1])//100)
        history=list(arrivals)
        for h in range(tick+1,path["horizon"]):
            before={p:b for p,b in current_plan.items() if a[p]+path["patients"][p]["service_steps"]>h}
            observed=state_rows(path,h,before,a);visible_features(observed,path["patients"],design,a,before,h)
            history.append(sum(r["arrival"]==h and r["pid"] not in before for r in observed))
            legacy_waiting_cost(observed,before,a,h,prior_forecast,zones,history)
            current_plan=policy(observed,zones,before,M)
            metrics=one_period(observed,zones,before,current_plan,pressure)
            for k,v in metrics.items():total[k]=v if k=="terminal_wait" else total[k]+v
            groups.update(group_period(observed,zones,before,current_plan))
            a.update({p:h for p in set(current_plan)-set(before)})
        values.append((total,groups))
    result=mean_value([t for t,g in values])
    for g in ("high","lower","protected","ordinary"):
        result[g+"_moves"]=mean(t[g+"_moves"] for _,t in values)
        exposure=sum(t[g+"_occupied"] for _,t in values)
        result[g+"_matching_rate"]=sum(t[g+"_matched"] for _,t in values)/max(1,exposure)
    return result


def forecast_pass(base, alternate):
    groups=("high","lower","protected","ordinary")
    safe=(safeguarded(alternate,base) and all(alternate[g+"_moves"]<=base[g+"_moves"]+1e-8 for g in groups)
          and all(alternate[g+"_matching_rate"]>=base[g+"_matching_rate"]-(.005 if g in ("lower","ordinary") else 0)-1e-8 for g in groups))
    improved=(alternate["moves"]<base["moves"]-1e-8 or alternate["high_matching_rate"]>base["high_matching_rate"]+1e-8
              or alternate["mismatch_rate"]<base["mismatch_rate"]-1e-8)
    return safe and improved


class BalancedPolicy(ClinicalRosterPolicy):
    """Reoptimize a near-optimal ordinary roster against its same-state risk action.

    The reference is reconstructed in each realized state, never copied from a
    different policy trajectory. The independent group caps prevent immediate
    redistribution of transfers. A deferral spends only accrued ordinary-group
    matching credit and remains within the original global mismatch allowance.
    """

    def __init__(self, cfg, pressure, design, forecast, prior_forecast, seed, knots):
        super().__init__(ClinicalConfig(cost_horizon=48), pressure, design, forecast, prior_forecast, seed, knots)
        self.balance_config = cfg
        self.move_counts = Counter()
        self.lower_occupied = self.unprotected_occupied = 0
        self.lower_loss = self.unprotected_loss = 0

    def decide(self, rows, zones, prev, M, admitted, tick, arrivals):
        start = perf_counter()
        cfg = self.balance_config
        prior_regret, prior_low, prior_score = self.total_regret, self.total_low_admitted, self.total_score_loss
        clinical = super().decide(rows, zones, prev, M, admitted, tick, arrivals)
        guard, stats = dict(self.last_audit), dict(self.last_stats)
        cf = check_assignment(rows, zones, prev, M, clinical)
        by_id = {r["pid"]: r for r in rows}
        considered = cf[4] > 0 and (cf[5] > 0 or bool(set(clinical)-set(prev)))
        risk = clinical
        risk_certificate = None
        if considered:
            candidate = solve_fixed_roster(rows, zones, prev, clinical, M, cf[4], self.pressure, self.knots,
                                           admitted, tick, self.move_counts, exact_cost=(cf[5], cf[4]))
            base_exposure = fixed_exposure(rows, zones, prev, clinical, self.pressure, self.knots,
                                           admitted, tick, self.move_counts)
            if candidate["exposure"] < base_exposure:
                risk = candidate["assignment"]
            risk_certificate = dict(candidate=candidate, clinical_exposure=base_exposure, accepted=risk!=clinical)

        self.lower_occupied += sum(by_id[p]["score"] < 4 for p in risk)
        self.unprotected_occupied += sum(max(by_id[p]["score"], by_id[p]["initial_score"]) < 4 for p in risk)
        lower_limit = cfg.deferral_bp*self.lower_occupied//10000
        union_limit = cfg.deferral_bp*self.unprotected_occupied//10000
        lower_slack = min(1, lower_limit-self.lower_loss, union_limit-self.unprotected_loss)
        if lower_slack < 0:
            raise AssertionError("Ordinary mismatch credits are negative")
        dstar = guard["minimum_mismatch"]
        allowed_D = min(guard["locked_mismatch"], dstar+guard["allowance"],
                        dstar+guard["cumulative_limit"]-prior_regret)
        mismatch_slack = min(lower_slack, max(0, allowed_D-cf[4]))
        history = dict(considered=considered, clinical=clinical, risk=risk, risk_certificate=risk_certificate,
                       alternate=None, accepted=False, lower_occupied=self.lower_occupied,
                       unprotected_occupied=self.unprotected_occupied, lower_limit=lower_limit,
                       unprotected_limit=union_limit, lower_loss_before=self.lower_loss,
                       unprotected_loss_before=self.unprotected_loss, lower_slack=lower_slack,
                       mismatch_slack=mismatch_slack, default_guard=guard, default_stats=stats,
                       lower_loss_delta=0, unprotected_loss_delta=0, forecast_plan=None,
                       forecast_validation=None, forecast_horizon=0, forecast_rejected=False)
        chosen = risk
        if considered:
            costs = [dict(r) for r in rows]
            clinical_admission_cost(costs, zones, prev, admitted, tick, arrivals, self.forecast, self.knots,
                                    mode="clinical", horizon=48, age_weight=.10)
            alternative = solve_balanced(costs, zones, prev, clinical, risk, M, self.pressure, self.knots,
                                         admitted, tick, self.move_counts, epsilon=cfg.epsilon,
                                         cutoff=guard["anchor_audit"]["low_cutoff"], cost_mode=cfg.cost_mode,
                                         lower_match_slack=lower_slack, mismatch_slack=mismatch_slack,
                                         release_min=cfg.release_min)
            history["alternate"] = alternative
            proposed = alternative["assignment"]
            accept = proposed != risk
            if accept and cfg.confirm and tick<59:
                horizon=min(3,59-tick);history["forecast_horizon"]=horizon
                def evaluate(count,seed):
                    paths=clinical_paths(rows,prev,admitted,tick,arrivals,horizon,count,seed,
                                         self.forecast,self.knots,"clinical",beds=len(zones))
                    return [forecast_balance(a,rows,zones,prev,M,admitted,tick,arrivals,paths,guard,prior_regret,
                                             prior_low,prior_score,self.pressure,self.design,self.prior_forecast)
                            for a in (risk,proposed)]
                seed=(self.seed*1000003+tick*9176+479+82347391)%2**32
                history["forecast_plan"]=evaluate(4,seed)
                accept=forecast_pass(*history["forecast_plan"])
                if accept:
                    history["forecast_validation"]=evaluate(6,(seed+1357913579)%2**32)
                    accept=forecast_pass(*history["forecast_validation"])
                history["forecast_rejected"]=not accept
            if accept:
                chosen=proposed
                base,actual=alternative["anchor"],alternative
                lower_loss=max(0,base["lower_matches"]-actual["lower_matches"])
                union_loss=max(0,base["ordinary_matches"]-actual["ordinary_matches"])
                self.lower_loss+=lower_loss
                self.unprotected_loss+=union_loss
                history.update(accepted=True,lower_loss_delta=lower_loss,unprotected_loss_delta=union_loss)
        f = check_assignment(rows, zones, prev, M, chosen)
        delta = max(0, f[4]-dstar)
        score_loss = (guard["priority_optimum"]-f[1])//100
        self.total_regret = prior_regret+delta
        self.total_score_loss = prior_score+score_loss
        if (self.total_regret > guard["cumulative_limit"] or delta > guard["allowance"]
                or not 0 <= score_loss <= guard["raw_loss_score"] or self.total_score_loss > guard["cumulative_loss_limit"]
                or self.lower_loss > lower_limit or self.unprotected_loss > union_limit):
            raise AssertionError("Balanced policy exceeded cumulative safety limits")
        self.move_counts.update(p for p,b in prev.items() if chosen[p]!=b)
        history.update(lower_loss_after=self.lower_loss, unprotected_loss_after=self.unprotected_loss)
        exposure = sum(max(1,by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b],0))
                       for p,b in chosen.items() if zones[b]!=by_id[p]["zone"])
        self.last_audit = dict(guard, regret=delta, cumulative_regret=self.total_regret,
                               credit=self.total_occupied-100*self.total_regret, raw_loss_score=score_loss,
                               total_score_loss=self.total_score_loss, forecast_cost=exposure,
                               candidate_path="balanced" if history["accepted"] else "balanced_risk",
                               balanced=history)
        self.last_stats = dict(stats, balanced_considered=considered, balanced_accepted=history["accepted"],
                               total_seconds=perf_counter()-start)
        return chosen
