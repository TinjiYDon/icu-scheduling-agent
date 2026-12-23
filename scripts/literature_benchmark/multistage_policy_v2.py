"""Forecast and search refinements for nonanticipating multi-period rollout.

Strict variants keep the old feasible frontier. The optional flex variant
also includes the prior bounded ordinary-score waiting policy and a new
release-probability candidate; critical reference admissions stay fixed.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from statistics import mean
from time import perf_counter

from evaluation import check_assignment, state_rows
from multistage_frontier import generate_candidates
from multistage_forecast_v2 import sample_paths
from multistage_policy import METRICS, mean_value, one_period, rank_value, safeguarded, visible_features
from pressure_exact import PressureGuardedPolicy
from run_stability_benchmark import CONFIGS, HIGH
from waiting_forecast import apply_waiting_features
from waiting_model import WaitingPolicy


@dataclass(frozen=True)
class RefinementConfig:
    horizon: int=3
    samples: int=4
    validation_samples: int=0
    variants: int=2
    primary: str="moves"
    targeted: bool=False
    flexible: bool=False
    clip_terminal: bool=False


def severe(r):
    return max(r["score"],r["initial_score"])>=HIGH


def legacy_waiting_cost(rows,prev,admitted,tick,forecast,zones,arrivals):
    apply_waiting_features(rows,prev,admitted,tick,forecast,beds=len(zones),horizon=24,age_weight=.10,variant="trend",
                           arrival_rate=mean(arrivals[-6:]))


def waiting_policy(pressure,occupied,regret,low,loss):
    policy=WaitingPolicy(CONFIGS["budget_010"],pressure,"pressure_queue",loss_limit=1,age_guard_steps=6,loss_budget_bp=2500)
    policy.total_occupied=occupied;policy.total_regret=regret;policy.total_low_admitted=low;policy.total_score_loss=loss
    return policy


def cost_candidate(policy,rows,zones,prev,M):
    plan=policy(rows,zones,prev,M);a=policy.last_audit
    return dict(assignment=plan,R=a["moves"],D=a["mismatch"],H=a["forecast_cost"],regret=a["regret"],
                score_loss=a["raw_loss_score"],n_low=a["n_low_ref"],path="bounded_ordinary_score",flex_audit=dict(a))


def candidate_pool(config,rows,zones,prev,M,pressure,occupied,regret,low,loss,forecast,prior_forecast,admitted,tick,arrivals,seed):
    # Targeted candidate generation changes the diversity ranking, never the certified frontier costs.
    if config.targeted:
        for r in rows:
            if r["pid"] not in prev:
                r["lookahead_duration"]=round(1000*(1-forecast.release_probability(r["zone"],r["scores_seen"],0,max(1,config.horizon))))
    strict,guard=generate_candidates(rows,zones,prev,M,pressure,occupied,regret,seed=seed,variants=config.variants)
    ref=strict[0]
    for c in strict:c.update(score_loss=0,n_low=0)
    if not config.flexible:return strict,guard,ref
    by_id={r["pid"]:r for r in rows}
    high_ref={p for p in set(ref["assignment"])-set(prev) if severe(by_id[p])}
    n_low=len(set(ref["assignment"])-set(prev)-high_ref)
    # The flexible experiment retains the severe roster of the strict reference,
    # including same-score strict candidates, so cumulative ordinary counts stay consistent.
    strict=[c for c in strict if {p for p in set(c["assignment"])-set(prev) if severe(by_id[p])}==high_ref]
    for c in strict:c["n_low"]=n_low
    legacy_rows=[dict(r) for r in rows]
    legacy_waiting_cost(legacy_rows,prev,admitted,tick,prior_forecast,zones,arrivals)
    anchor=cost_candidate(waiting_policy(pressure,occupied,regret,low,loss),legacy_rows,zones,prev,M)
    # Forecast the chance of early bed release rather than only the mean residual length.
    # A mild age adjustment keeps the preference for already-waiting ordinary patients.
    release_rows=[dict(r) for r in rows]
    for r in release_rows:
        if r["pid"] not in prev:
            burden=sum(width*(1-forecast.release_probability(r["zone"],r["scores_seen"],0,h)) for h,width in ((1,1),(3,2),(6,3),(12,6)))
            r["waiting_cost"]=round(100*(burden-.08*min(r["wait_steps"],24)*(1+.1*r["score"])))
    alternative=cost_candidate(waiting_policy(pressure,occupied,regret,low,loss),release_rows,zones,prev,M)
    ordered=[anchor];seen={tuple(sorted(anchor["assignment"].items()))}
    for c in (*strict,alternative):
        key=tuple(sorted(c["assignment"].items()))
        if key not in seen:ordered.append(c);seen.add(key)
    return ordered,guard,ref


def rollout(candidate,guard,rows,zones,prev,admitted,tick,M,pressure,design,path,config,old_loss,low,score_loss,prior_forecast,arrivals):
    if not config.flexible:
        from multistage_policy import rollout_value
        return rollout_value(candidate,guard,rows,zones,prev,admitted,tick,M,pressure,design,path,config.horizon,old_loss)
    plan=candidate["assignment"];total=one_period(rows,zones,prev,plan,pressure)
    a={**admitted,**{p:tick for p in set(plan)-set(prev)}}
    policy=waiting_policy(pressure,guard["cumulative_occupied"],old_loss+candidate["regret"],low+candidate["n_low"],score_loss+candidate["score_loss"])
    patients=path["patients"];arrival_history=list(arrivals)
    for h in range(tick+1,tick+config.horizon+1):
        current={p:b for p,b in plan.items() if a[p]+patients[p]["service_steps"]>h}
        observed=state_rows(path,h,current,a);visible_features(observed,patients,design,a,current,h)
        arrival_history.append(sum(r["arrival"]==h and r["pid"] not in current for r in observed))
        legacy_waiting_cost(observed,current,a,h,prior_forecast,zones,arrival_history)
        plan=policy(observed,zones,current,M)
        value=one_period(observed,zones,current,plan,pressure)
        for k in METRICS[:-1]:total[k]+=value[k]
        total["terminal_wait"]=value["terminal_wait"]
        a.update({p:h for p in set(plan)-set(current)})
    return total


class RefinedPolicy:
    def __init__(self,config,pressure,design,forecast,prior_forecast,seed):
        self.config=config;self.pressure=pressure;self.design=design;self.forecast=forecast;self.prior_forecast=prior_forecast;self.seed=seed
        self.total_occupied=self.total_regret=self.total_low_admitted=self.total_score_loss=0
        self.last_audit={};self.last_stats={}

    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        start=perf_counter();cfg=self.config
        # The evaluation window ends after decision 59. Its boundary is part of
        # the public simulation protocol, not a private future patient event.
        if cfg.clip_terminal:cfg=replace(cfg,horizon=min(cfg.horizon,max(0,59-tick)))
        seed=(self.seed*1000003+tick*9176+479)%2**32
        candidates,guard,ref=candidate_pool(cfg,rows,zones,prev,M,self.pressure,self.total_occupied,self.total_regret,
            self.total_low_admitted,self.total_score_loss,self.forecast,self.prior_forecast,admitted,tick,arrivals,seed)
        anchor=candidates[0];values=[];confirmation=None;selected=0;proposed=0

        def evaluate(choices,count,draw_seed):
            paths=sample_paths(rows,prev,admitted,tick,arrivals,cfg.horizon,count,draw_seed,self.forecast,beds=len(zones))
            return [mean_value([rollout(c,guard,rows,zones,prev,admitted,tick,M,self.pressure,self.design,path,cfg,
                    self.total_regret,self.total_low_admitted,self.total_score_loss,self.prior_forecast,arrivals) for path in paths]) for c in choices]

        if len(candidates)>1 and cfg.horizon>0:
            values=evaluate(candidates,cfg.samples,seed)
            best=rank_value(values[0],cfg)
            for i,v in enumerate(values[1:],1):
                key=rank_value(v,cfg)
                if safeguarded(v,values[0]) and key<best:selected,best=i,key
            proposed=selected
            if selected and cfg.validation_samples:
                confirmation=evaluate([anchor,candidates[selected]],cfg.validation_samples,(seed+1357913579)%2**32)
                # Candidate selection and this new Monte Carlo check use disjoint draws.
                # An unsuccessful check goes directly to the anchor, not another searched candidate.
                if not safeguarded(confirmation[1],confirmation[0]) or rank_value(confirmation[1],cfg)>=rank_value(confirmation[0],cfg):selected=0
        c=candidates[selected];f=check_assignment(rows,zones,prev,M,c["assignment"])
        assert f[1]==guard["priority_optimum"]-100*c["score_loss"] and f[4]==c["D"] and f[5]==c["R"]
        self.total_occupied=guard["cumulative_occupied"];self.total_regret+=c["regret"]
        self.total_low_admitted+=c["n_low"];self.total_score_loss+=c["score_loss"]
        require=self.total_regret<=guard["cumulative_limit"] and self.total_score_loss<=self.total_low_admitted*25//100
        if not require:raise AssertionError("Cumulative budget of refined rollout exceeded")
        self.last_audit=dict(**guard,regret=c["regret"],cumulative_regret=self.total_regret,forecast_cost=c["H"],
            ref_D=ref["D"],ref_R=ref["R"],ref_regret=ref["regret"],credit=self.total_occupied-100*self.total_regret,
            raw_loss_score=c["score_loss"],total_score_loss=self.total_score_loss,n_low_ref=c["n_low"],
            total_low_admitted=self.total_low_admitted,cumulative_loss_limit=self.total_low_admitted*25//100,
            flexible=cfg.flexible,flex_audit=c.get("flex_audit"),anchor_D=anchor["D"],anchor_R=anchor["R"],anchor_score_loss=anchor["score_loss"])
        self.last_stats=dict(candidates=len(candidates),chosen=selected,proposed=proposed,changed=c["assignment"]!=anchor["assignment"],
            changed_vs_strict=c["assignment"]!=ref["assignment"],budget_changed=c["regret"]!=ref["regret"],
            forecast_evaluated=bool(values),validation_checked=confirmation is not None,validation_rejected=bool(proposed and not selected),
            effective_horizon=cfg.horizon,expected_reference=values[0] if values else None,
            expected_proposed=values[proposed] if values else None,expected_chosen=values[selected] if values else None,
            validation_reference=confirmation[0] if confirmation else None,validation_candidate=confirmation[1] if confirmation else None,
            duration_seconds=perf_counter()-start)
        return c["assignment"]
