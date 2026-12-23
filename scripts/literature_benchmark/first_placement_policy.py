"""First admission placement on a rolling clinical/proactive reference."""
from collections import Counter
from dataclasses import dataclass
from statistics import mean
from time import perf_counter

from first_placement_solver import solve_first
from placement_forecast import WardDemandForecast, HORIZONS, placement_release_prediction, projection_digest
from proactive_refinement_policy import ProactiveConfig, ProactivePolicy
from clinical_los_policy import clinical_admission_cost, clinical_paths
from balanced_refinement_policy import group_period
from evaluation import check_assignment, state_rows
from multistage_policy import one_period, mean_value, safeguarded, visible_features
from multistage_policy_v2 import waiting_policy, legacy_waiting_cost


@dataclass(frozen=True)
class PlacementConfig:
    mode: str
    objective_mode: str = "first"
    epsilon: int = 300
    adaptive: bool = True
    confirm: bool = False


def rollout_placement(plan,rows,zones,prev,M,admitted,tick,arrivals,paths,guard,prior_regret,
                      prior_low,prior_score,pressure,design,prior_forecast):
    """Evaluate future admissions and moves over paired forecast paths only."""
    f=check_assignment(rows,zones,prev,M,plan);values=[]
    for path in paths:
        a={**admitted};a.update({p:tick for p in plan if p not in prev})
        old_at_root=set(prev);current=dict(plan)
        policy=waiting_policy(pressure,guard["cumulative_occupied"],prior_regret+max(0,f[4]-guard["minimum_mismatch"]),
                              prior_low+guard["n_low_ref"],prior_score+(guard["priority_optimum"]-f[1])//100)
        total=one_period(rows,zones,prev,plan,pressure);groups=group_period(rows,zones,prev,plan)
        extra=Counter();history=list(arrivals)

        def count(visible,before,chosen):
            by_id={r["pid"]:r for r in visible}
            for p in set(chosen)-set(before):
                extra["first_all"]+=1;extra["matched_all"]+=int(zones[chosen[p]]==by_id[p]["zone"])
                if by_id[p]["score"]>=4:
                    extra["first_high"]+=1;extra["matched_high"]+=int(zones[chosen[p]]==by_id[p]["zone"])
            extra["new_moves"]+=sum(p not in old_at_root and chosen[p]!=b for p,b in before.items())
            extra["ordinary_wait"]+=2*sum(r["initial_score"]<4 and r["pid"] not in chosen for r in visible)
        count(rows,prev,plan)
        for h in range(tick+1,path["horizon"]):
            before={p:b for p,b in current.items() if a[p]+path["patients"][p]["service_steps"]>h}
            observed=state_rows(path,h,before,a);visible_features(observed,path["patients"],design,a,before,h)
            history.append(sum(r["arrival"]==h and r["pid"] not in before for r in observed))
            legacy_waiting_cost(observed,before,a,h,prior_forecast,zones,history)
            current=policy(observed,zones,before,M)
            v=one_period(observed,zones,before,current,pressure)
            for k,x in v.items():total[k]=x if k=="terminal_wait" else total[k]+x
            groups.update(group_period(observed,zones,before,current));count(observed,before,current)
            a.update({p:h for p in set(current)-set(before)})
        values.append((total,groups,extra))
    result=mean_value([v[0] for v in values])
    for g in ("high","lower","protected","ordinary"):
        result[g+"_moves"]=mean(v[1][g+"_moves"] for v in values)
        result[g+"_matching_rate"]=sum(v[1][g+"_matched"] for v in values)/max(1,sum(v[1][g+"_occupied"] for v in values))
    for g in ("high","all"):
        n=sum(v[2]["first_"+g] for v in values)
        result["first_"+g+"_rate"]=sum(v[2]["matched_"+g] for v in values)/max(1,n)
    result["new_moves"]=mean(v[2]["new_moves"] for v in values)
    result["ordinary_wait"]=mean(v[2]["ordinary_wait"] for v in values)
    return result


def forecast_accept(base,alt):
    eps=1e-8;groups=("high","lower","protected","ordinary")
    safe=(safeguarded(alt,base) and alt["ordinary_wait"]<=base["ordinary_wait"]+eps
          and alt["new_moves"]<=base["new_moves"]+eps
          and all(alt[g+"_moves"]<=base[g+"_moves"]+eps for g in groups)
          and all(alt[g+"_matching_rate"]>=base[g+"_matching_rate"]-.005-eps for g in groups)
          and alt["first_high_rate"]>=base["first_high_rate"]-eps and alt["first_all_rate"]>=base["first_all_rate"]-.005-eps)
    improved=(alt["new_moves"]<base["new_moves"]-eps or alt["first_high_rate"]>base["first_high_rate"]+eps
              or alt["moves"]<base["moves"]-eps or alt["first_all_rate"]>base["first_all_rate"]+eps)
    return safe and improved


class PlacementPolicy(ProactivePolicy):
    """Keep previous action feasible; optimize the first ward and future capacity."""
    def __init__(self,cfg,pressure,design,forecast,prior_forecast,seed,knots):
        super().__init__(ProactiveConfig(300,"placement",4),pressure,design,forecast,prior_forecast,seed,knots)
        self.placement_config=cfg
        if not hasattr(forecast,"ward_demand_projection"):
            forecast.ward_demand_projection=WardDemandForecast(forecast)
        self.demand=forecast.ward_demand_projection
        self.observed=Counter()

    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        start=perf_counter();cfg=self.placement_config
        self.demand.history_update(self.observed,rows,prev,tick)
        if sum(self.observed.values())!=sum(arrivals):raise AssertionError("Ward-specific observed arrivals differ")
        before_moves=self.move_counts.copy();prior_regret,prior_low,prior_score=self.total_regret,self.total_low_admitted,self.total_score_loss
        anchor=super().decide(rows,zones,prev,M,admitted,tick,arrivals)
        guard,stats=dict(self.last_audit),dict(self.last_stats);clinical=guard["proactive"]["clinical"]
        base_f=check_assignment(rows,zones,prev,M,anchor);by_id={r["pid"]:r for r in rows}
        new=set(anchor)-set(prev);unmatched=sum(zones[anchor[p]]!=by_id[p]["zone"] for p in new)
        horizons=tuple(h for h in HORIZONS if h<=59-tick)
        considered=bool(new and horizons and (unmatched or (cfg.mode!="fixed" and len(rows)>len(anchor))))
        trace=dict(considered=considered,anchor=anchor,default_guard=guard,default_stats=stats,alternate=None,
                   accepted=False,projection_sha256=None,forecast_plan=None,forecast_validation=None,
                   forecast_horizon=0,forecast_rejected=False,forecast_evaluation=None)
        chosen=anchor
        if considered:
            projection=self.demand.project(rows,zones,prev,anchor,admitted,tick,arrivals,self.observed,self.knots,adaptive=cfg.adaptive)
            trace["projection_sha256"]=projection_digest(projection)
            costs=[dict(r) for r in rows]
            clinical_admission_cost(costs,zones,prev,admitted,tick,arrivals,self.forecast,self.knots,mode="clinical",horizon=48,age_weight=.10)
            alt=solve_first(costs,zones,prev,anchor,clinical,M,self.pressure,self.knots,admitted,tick,before_moves,
                            cutoff=guard["anchor_audit"]["low_cutoff"],epsilon=cfg.epsilon,projection=projection,
                            mode=cfg.mode,objective_mode=cfg.objective_mode)
            trace["alternate"]=alt
            proposed=alt["assignment"];accept=proposed!=anchor
            if accept and cfg.confirm:
                horizon=min(4,59-tick);trace["forecast_horizon"]=horizon
                seed=(self.seed*1000003+tick*9176+479+40979293)%2**32
                def evaluate(count,seed):
                    paths=clinical_paths(rows,prev,admitted,tick,arrivals,horizon,count,seed,self.forecast,self.knots,"clinical",beds=len(zones))
                    return [rollout_placement(p,rows,zones,prev,M,admitted,tick,arrivals,paths,guard,prior_regret,
                                              prior_low,prior_score,self.pressure,self.design,self.prior_forecast) for p in (anchor,proposed)]
                try:
                    trace["forecast_plan"]=evaluate(4,seed);accept=forecast_accept(*trace["forecast_plan"])
                    if accept:
                        trace["forecast_validation"]=evaluate(6,(seed+1357913579)%2**32);accept=forecast_accept(*trace["forecast_validation"])
                except RuntimeError as exc:
                    message=str(exc)
                    if not (("unresolved" in message.lower() or "uncertified" in message.lower())
                            and message.rsplit(":",1)[-1].strip() in ("UNKNOWN","FEASIBLE")):
                        raise
                    trace["forecast_unresolved"]=message;accept=False
                trace["forecast_rejected"]=not accept
            if accept:chosen=proposed;trace["accepted"]=True
        if horizons:
            # Record calibration inputs for the actual action at every visible step.
            # Evaluation of actual future outcomes is done by the external runner.
            demand=self.demand.arrivals(zones,arrivals,self.observed,horizons)
            trace["forecast_evaluation"]=dict(horizons=list(horizons),
                **{k:demand[k] for k in ("arrival_count_high","arrival_count_total","static_count_high","static_count_total")},
                release=placement_release_prediction(rows,zones,prev,chosen,admitted,tick,self.knots,horizons))
        f=check_assignment(rows,zones,prev,M,chosen);delta=max(0,f[4]-guard["minimum_mismatch"]);score=(guard["priority_optimum"]-f[1])//100
        self.total_regret=prior_regret+delta;self.total_score_loss=prior_score+score
        if (f[4]>base_f[4] or f[5]>base_f[5] or not 0<=score<=guard["raw_loss_score"] or self.total_regret>guard["cumulative_limit"]
                or delta>guard["allowance"] or self.total_score_loss>guard["cumulative_loss_limit"]):
            raise AssertionError("First placement exceeded previous quality bounds")
        self.move_counts=before_moves;self.move_counts.update(p for p,b in prev.items() if chosen[p]!=b)
        exposure=sum(max(1,by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b],0)) for p,b in chosen.items() if zones[b]!=by_id[p]["zone"])
        outer={k:v for k,v in guard.items() if k!="proactive"}
        self.last_audit=dict(outer,regret=delta,cumulative_regret=self.total_regret,credit=self.total_occupied-100*self.total_regret,
                             raw_loss_score=score,total_score_loss=self.total_score_loss,forecast_cost=exposure,
                             candidate_path="first_placement" if trace["accepted"] else "placement_anchor",placement=trace)
        self.last_stats=dict(stats,placement_considered=considered,placement_accepted=trace["accepted"],total_seconds=perf_counter()-start)
        return chosen
