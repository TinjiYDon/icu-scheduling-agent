"""Destination-aware placement and a bounded deferral of short-stay high rematches."""
from collections import Counter
from dataclasses import dataclass
from time import perf_counter

from churn_refinement_policy import local_pressure
from churn_roster_solver import fixed_exposure, solve_fixed_roster
from clinical_los_policy import ClinicalConfig, ClinicalRosterPolicy, clinical_admission_cost
from evaluation import check_assignment
from balanced_proactive_solver import solve_proactive


@dataclass(frozen=True)
class ProactiveConfig:
    epsilon: int
    mode: str
    pressure_scale: int
    high_budget_bp: int = 0
    lower_budget_bp: int = 0
    release_min: float = .2


class ProactivePolicy(ClinicalRosterPolicy):
    def __init__(self,cfg,pressure,design,forecast,prior_forecast,seed,knots):
        super().__init__(ClinicalConfig(cost_horizon=48),pressure,design,forecast,prior_forecast,seed,knots)
        self.proactive_config=cfg
        self.move_counts=Counter()
        self.occupancy=Counter();self.match_loss=Counter()

    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        start=perf_counter();cfg=self.proactive_config
        prior_regret,prior_score=self.total_regret,self.total_score_loss
        clinical=super().decide(rows,zones,prev,M,admitted,tick,arrivals)
        guard,stats=dict(self.last_audit),dict(self.last_stats)
        f=check_assignment(rows,zones,prev,M,clinical);by_id={r["pid"]:r for r in rows}
        considered=f[4]>0 and (f[5]>0 or bool(set(clinical)-set(prev)))
        risk=clinical;cert=None
        if considered:
            c=solve_fixed_roster(rows,zones,prev,clinical,M,f[4],self.pressure,self.knots,admitted,tick,self.move_counts,
                                 exact_cost=(f[5],f[4]))
            old=fixed_exposure(rows,zones,prev,clinical,self.pressure,self.knots,admitted,tick,self.move_counts)
            if c["exposure"]<old:risk=c["assignment"]
            cert=dict(candidate=c,clinical_exposure=old,accepted=risk!=clinical)
        self.occupancy.update("high" if by_id[p]["score"]>=4 else "lower" for p in risk)
        self.occupancy.update("protected" if max(by_id[p]["score"],by_id[p]["initial_score"])>=4 else "ordinary" for p in risk)
        limits={g:(cfg.high_budget_bp if g in ("high","protected") else cfg.lower_budget_bp)*self.occupancy[g]//10000
                for g in ("high","protected","lower","ordinary")}
        high_slack=min(1,limits["high"]-self.match_loss["high"],limits["protected"]-self.match_loss["protected"])
        low_slack=min(1,limits["lower"]-self.match_loss["lower"],limits["ordinary"]-self.match_loss["ordinary"])
        if min(high_slack,low_slack)<0:raise AssertionError("Group matching credit overspent")
        dstar=guard["minimum_mismatch"]
        # Deferral may exceed the original per-period mismatch allowance by one,
        # but cannot exceed the original cumulative 1% limit or locked endpoint.
        original_limit=min(guard["locked_mismatch"],dstar+guard["allowance"])
        upper=min(guard["locked_mismatch"],dstar+guard["cumulative_limit"]-prior_regret,
                  original_limit+(cfg.mode=="deferral"),f[4]+1)
        mismatch_slack=min(high_slack,max(0,upper-f[4])) if cfg.mode=="deferral" else 0
        dest={g:cfg.pressure_scale*v for g,v in local_pressure(rows,zones,prev,risk,admitted,tick,arrivals,
                                                               self.forecast,self.knots,self.design,self.pressure).items()}
        history=dict(considered=considered,clinical=clinical,risk=risk,risk_certificate=cert,alternate=None,accepted=False,
                     default_guard=guard,default_stats=stats,occupancy=dict(self.occupancy),limits=limits,
                     loss_before=dict(self.match_loss),high_slack=high_slack,lower_slack=low_slack,
                     mismatch_slack=mismatch_slack,high_dest_pressure=dest,loss_delta={},deferred_high=[])
        chosen=risk
        if considered:
            costs=[dict(r) for r in rows]
            clinical_admission_cost(costs,zones,prev,admitted,tick,arrivals,self.forecast,self.knots,
                                    mode="clinical",horizon=48,age_weight=.10)
            other=solve_proactive(costs,zones,prev,clinical,risk,M,self.pressure,self.knots,admitted,tick,self.move_counts,
                                  epsilon=cfg.epsilon,cutoff=guard["anchor_audit"]["low_cutoff"],mode=cfg.mode,
                                  lower_match_slack=low_slack,high_match_slack=high_slack,mismatch_slack=mismatch_slack,
                                  release_min=cfg.release_min,high_dest_pressure=dest)
            history["alternate"]=other;chosen=other["assignment"];history["accepted"]=chosen!=risk
            if chosen!=risk:
                # Charge a deferred individual even when another member restores
                # the group match count. Keep both current and union ledgers.
                deferred=[p for p in prev if by_id[p]["score"]>=4 and zones[risk[p]]==by_id[p]["zone"]
                          and zones[chosen[p]]!=by_id[p]["zone"]]
                deltas={g:max(0,other["anchor"][g+"_matches"]-other[g+"_matches"],
                              len(deferred) if g in ("high","protected") else 0) for g in limits}
                self.match_loss.update(deltas);history.update(loss_delta=deltas,deferred_high=sorted(deferred))
        actual=check_assignment(rows,zones,prev,M,chosen)
        delta=max(0,actual[4]-dstar);score=(guard["priority_optimum"]-actual[1])//100
        self.total_regret=prior_regret+delta;self.total_score_loss=prior_score+score
        if (self.total_regret>guard["cumulative_limit"] or actual[4]>upper or delta>guard["allowance"]+(cfg.mode=="deferral")
                or not 0<=score<=guard["raw_loss_score"] or self.total_score_loss>guard["cumulative_loss_limit"]
                or any(self.match_loss[g]>limits[g] for g in limits)):
            raise AssertionError("Proactive group/global limits exceeded")
        self.move_counts.update(p for p,b in prev.items() if chosen[p]!=b)
        history["loss_after"]=dict(self.match_loss)
        exposure=sum(max(1,by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b],0)) for p,b in chosen.items() if zones[b]!=by_id[p]["zone"])
        self.last_audit=dict(guard,regret=delta,cumulative_regret=self.total_regret,credit=self.total_occupied-100*self.total_regret,
                             raw_loss_score=score,total_score_loss=self.total_score_loss,forecast_cost=exposure,
                             candidate_path="proactive" if history["accepted"] else "proactive_risk",proactive=history)
        self.last_stats=dict(stats,proactive_considered=considered,proactive_accepted=history["accepted"],total_seconds=perf_counter()-start)
        return chosen
