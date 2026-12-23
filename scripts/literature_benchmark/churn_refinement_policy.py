"""Bounded deferral of noncritical rematches in the clinical fixed-roster model.

The original clinical action is computed on the realized state and remains the
fallback. With an observed queue, spend a separate accrued sub-budget for at
most one additional mismatched patient-period, only for a certified saving in
current transfers. The complete admission roster is fixed. An optional
independent rollout check tests whether the deferral saves future transfers.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from collections import Counter
from time import perf_counter

from clinical_los_policy import ClinicalConfig, ClinicalRosterPolicy, clinical_paths, clinical_admission_cost, conditional_release
from multistage_forecast_v2 import arrival_mean
from churn_admission_solver import solve_near_roster
from churn_roster_solver import solve_fixed_roster, fixed_exposure
from evaluation import check_assignment, state_rows
from multistage_policy import METRICS, mean_value, one_period, visible_features
from multistage_policy_v2 import rollout, severe, waiting_policy, legacy_waiting_cost


@dataclass(frozen=True)
class ChurnConfig:
    queue_budget_bp: int = 35
    instant_cap: int = 1
    confirm: bool = False
    same_face: bool = False
    min_queue_bp: int = 0
    admission_epsilon: int | None = None
    release_horizon: int = 0
    release_min: float = 0.
    window: bool = False
    same_face_all: bool = False
    dynamic_risk: bool = False


def comparison(candidate, baseline, extra, strict_moves):
    """Permit the immediate extra patient-period only; guard future mismatch."""
    eps=1e-8
    motion=(candidate["moves"]<baseline["moves"]-eps if strict_moves else candidate["moves"]<=baseline["moves"]+eps)
    return (motion and candidate["queue_value"]<=baseline["queue_value"]+eps
            and candidate["initial_high_wait"]<=baseline["initial_high_wait"]+eps
            and candidate["current_high_wait"]<=baseline["current_high_wait"]+eps
            and candidate["new_admissions"]>=baseline["new_admissions"]-eps
            and candidate["mismatch"]<=baseline["mismatch"]+extra+.0025*baseline["occupied"]+eps)


def local_pressure(rows,zones,prev,default,admitted,tick,arrivals,forecast,knots,design,pressure):
    """Ward-specific projected backlog per bed, from the current observed roster."""
    caps=Counter(zones.values());counts=design["development_zone_counts"];total=sum(counts.values())
    pending=Counter(r["zone"] for r in rows if r["pid"] not in default)
    freed=Counter();new=arrival_mean(arrivals,len(zones),min(6,max(0,59-tick)),forecast)
    for r in rows:
        p=r["pid"]
        if p in default:
            h=min(6,max(0,59-tick));spent=tick-admitted[p] if p in prev else 0
            freed[zones[default[p]]]+=float(conditional_release(knots,r["clinical_cdf"],spent,[h])[0])
    return {g:min(700,pressure.get(g,0)+round(100*max(0,pending[g]+new*counts.get(g,0)/total-freed[g])/caps[g])) for g in caps}


def window_rollout(candidate,guard,rows,zones,prev,admitted,tick,M,pressure,design,path,cfg,
                   regret,low,loss,prior_forecast,arrivals,queue_occupied,queue_regret,budget_bp):
    """A three-period recourse: continue budgeted deferral for two periods, then repair.

    Continuation decisions only observe that simulated time's state. The same
    queued/global ledgers apply rather than giving each period a fresh budget.
    """
    plan=candidate["assignment"];total=one_period(rows,zones,prev,plan,pressure)
    a={**admitted,**{p:tick for p in set(plan)-set(prev)}}
    policy=waiting_policy(pressure,guard["cumulative_occupied"],regret+candidate["regret"],low+candidate["n_low"],loss+candidate["score_loss"])
    queue_regret+=candidate["regret"];patients=path["patients"];arrival_history=list(arrivals)
    active=True
    for h in range(tick+1,tick+cfg.horizon+1):
        current={p:b for p,b in plan.items() if a[p]+patients[p]["service_steps"]>h}
        observed=state_rows(path,h,current,a);visible_features(observed,patients,design,a,current,h)
        arrival_history.append(sum(r["arrival"]==h and r["pid"] not in current for r in observed))
        legacy_waiting_cost(observed,current,a,h,prior_forecast,zones,arrival_history)
        previous_regret=policy.total_regret;plan=policy(observed,zones,current,M);audit=policy.last_audit
        queued=len(observed)>len(zones)
        if queued:queue_occupied+=len(plan)
        if active and queued and h<=tick+2 and audit["moves"]>0:
            credit=min(budget_bp*queue_occupied//10000-queue_regret,audit["cumulative_limit"]-previous_regret,1)
            upper=min(audit["locked_mismatch"],audit["minimum_mismatch"]+max(0,credit),audit["mismatch"]+1)
            if upper>audit["mismatch"]:
                other=solve_fixed_roster(observed,zones,current,plan,M,upper,pressure,[],a,h,{},risk_tie=False)
                if other["R"]<audit["moves"]:
                    plan=other["assignment"];delta=max(0,other["D"]-audit["minimum_mismatch"])
                    policy.total_regret=previous_regret+delta;queue_regret+=delta
                else:active=False
            else:active=False
        else:active=False
        value=one_period(observed,zones,current,plan,pressure)
        for k in METRICS[:-1]:total[k]+=value[k]
        total["terminal_wait"]=value["terminal_wait"]
        a.update({p:h for p in set(plan)-set(current)})
    return total


class ChurnPolicy(ClinicalRosterPolicy):
    def __init__(self,config,pressure,design,forecast,prior_forecast,seed,knots):
        super().__init__(ClinicalConfig(cost_horizon=48),pressure,design,forecast,prior_forecast,seed,knots)
        self.churn_config=config
        self.queue_occupied=self.queue_regret=0
        self.move_counts=Counter()
        self.window_until=-1

    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        start=perf_counter();cfg=self.churn_config
        occupied,regret,low,loss=self.total_occupied,self.total_regret,self.total_low_admitted,self.total_score_loss
        default=super().decide(rows,zones,prev,M,admitted,tick,arrivals)
        baseline_guard=dict(self.last_audit);baseline_stats=dict(self.last_stats)
        f=check_assignment(rows,zones,prev,M,default)
        queue=max(0,len(rows)-len(zones));queued=bool(queue)
        n=len(default)
        if queued:self.queue_occupied+=n
        limit=cfg.queue_budget_bp*self.queue_occupied//10000
        global_credit=baseline_guard["cumulative_limit"]-regret
        gross_credit=max(0,min(limit-self.queue_regret,global_credit)) if queued else 0
        credit=min(gross_credit,cfg.instant_cap)
        eligible=queued and queue*10000>=cfg.min_queue_bp*len(zones)
        risk_eligible=cfg.same_face_all and f[4]>0 and (f[5]>0 or bool(set(default)-set(prev)))
        dstar=baseline_guard["minimum_mismatch"]
        upper=min(baseline_guard["locked_mismatch"],dstar+credit,f[4]+cfg.instant_cap) if eligible else f[4]
        upper=max(f[4],upper)
        if (cfg.same_face and not credit) or cfg.admission_epsilon is not None or cfg.same_face_all:upper=f[4]
        history=dict(queue=queue,eligible=eligible,risk_eligible=risk_eligible,queue_occupied=self.queue_occupied,queue_regret_before=self.queue_regret,
                     queue_limit=limit,global_credit=global_credit,queue_allowance=credit,upper=upper,
                     default_R=f[5],default_D=f[4],default_regret=baseline_guard["regret"],
                     default_score_loss=baseline_guard["raw_loss_score"],
                     default_forecast_cost=baseline_guard["forecast_cost"],default_path=baseline_guard["candidate_path"],
                     considered=False,proposed=False,accepted=False,reason="ineligible",alternate=None,
                     default_assignment=None,expected_default=None,expected_alternate=None,
                     confirmation_default=None,confirmation_alternate=None,release_probabilities=None,risk_pressure=None,
                     window_before=self.window_until,window_after=-1,gross_credit=gross_credit)
        chosen=default
        by_id={r["pid"]:r for r in rows}
        anchor_audit=baseline_guard["anchor_audit"]
        ordinary_choice=bool(anchor_audit["n_low_ref"] and any(p not in default and not severe(by_id[p]) for p in by_id))
        continuing=cfg.window and tick<=self.window_until
        cooldown=cfg.window and self.window_until>=0 and tick==self.window_until+1
        window_possible=not cfg.window or continuing or (not cooldown and gross_credit>=3 and tick<=56)
        if (eligible or risk_eligible) and window_possible and (f[5]>0 or risk_eligible) and (upper>f[4] or cfg.same_face or cfg.same_face_all or (cfg.admission_epsilon is not None and ordinary_choice)):
            history["considered"]=True;history["default_assignment"]=default
            risk_pressure=(local_pressure(rows,zones,prev,default,admitted,tick,arrivals,self.forecast,self.knots,self.design,self.pressure)
                           if cfg.dynamic_risk else self.pressure)
            history["risk_pressure"]=dict(risk_pressure)
            if cfg.admission_epsilon is None:
                alternate=solve_fixed_roster(rows,zones,prev,default,M,upper,risk_pressure,self.knots,admitted,tick,self.move_counts,
                                              exact_cost=(f[5],f[4]) if cfg.same_face_all else None)
            else:
                cost_rows=[dict(r) for r in rows]
                clinical_admission_cost(cost_rows,zones,prev,admitted,tick,arrivals,self.forecast,self.knots,mode="clinical",horizon=48,age_weight=.10)
                alternate=solve_near_roster(cost_rows,zones,prev,default,M,upper,self.pressure,self.knots,admitted,tick,self.move_counts,
                                           epsilon=cfg.admission_epsilon,loss_cap=anchor_audit["loss_cap"],cutoff=anchor_audit["low_cutoff"])
            other=alternate["assignment"]
            af=check_assignment(rows,zones,prev,M,other)
            if (cfg.admission_epsilon is None and (set(other)!=set(default) or af[1]!=f[1])) or af[4]>upper or af[5]>f[5]:
                raise AssertionError("Alternate violates the fixed roster or certified bounds")
            if {p for p in default if severe(by_id[p])}!={p for p in other if severe(by_id[p])}:
                raise AssertionError("High-priority roster differs")
            if any(zones[default[p]]==by_id[p]["zone"] and zones[other[p]]!=by_id[p]["zone"]
                   for p in default if severe(by_id[p])):
                raise AssertionError("A matched high-priority patient loses the preferred ward")
            if any(zones[b]==by_id[p]["zone"] and other[p]!=b for p,b in prev.items()):
                raise AssertionError("A matched incumbent moves")
            saved=f[5]-af[5];extra=max(0,af[4]-f[4]);risk_default=fixed_exposure(rows,zones,prev,default,risk_pressure,self.knots,admitted,tick,self.move_counts)
            same_cost_improved=af[4]==f[4] and af[5]==f[5] and alternate["exposure"]<risk_default
            valid=same_cost_improved if cfg.same_face_all else saved>0 or (cfg.same_face and same_cost_improved)
            history.update(alternate=dict(alternate,R=af[5],D=af[4]),
                           default_exposure=risk_default,proposed=valid,reason="no_saving" if not valid else "direct")
            if valid and cfg.release_horizon:
                people=[p for p,b in prev.items() if default[p]!=b and other[p]==b]
                probs={p:float(conditional_release(self.knots,by_id[p]["clinical_cdf"],tick-admitted[p],[cfg.release_horizon])[0]) for p in people}
                history["release_probabilities"]=probs
                valid=bool(probs) and min(probs.values())>=cfg.release_min
                if not valid:history["reason"]="release_rejected"
            if valid:
                selected=True
                if cfg.confirm and not continuing:
                    horizon=min(self.config.horizon,max(0,59-tick))
                    rollout_cfg=replace(self.config,horizon=horizon)
                    def candidate(a,values):
                        return dict(assignment=a,R=values[5],D=values[4],regret=max(0,values[4]-dstar),
                                    n_low=baseline_guard["n_low_ref"],score_loss=(baseline_guard["priority_optimum"]-values[1])//100)
                    candidates=(candidate(default,f),candidate(other,af))
                    def evaluate(count,seed):
                        paths=clinical_paths(rows,prev,admitted,tick,arrivals,horizon,count,seed,self.forecast,self.knots,"clinical",beds=len(zones))
                        if cfg.window:
                            base=mean_value([rollout(candidates[0],baseline_guard,rows,zones,prev,admitted,tick,M,self.pressure,self.design,path,rollout_cfg,
                                                    regret,low,loss,self.prior_forecast,arrivals) for path in paths])
                            alt=mean_value([window_rollout(candidates[1],baseline_guard,rows,zones,prev,admitted,tick,M,self.pressure,self.design,path,rollout_cfg,
                                                    regret,low,loss,self.prior_forecast,arrivals,self.queue_occupied,self.queue_regret,cfg.queue_budget_bp) for path in paths])
                            return [base,alt]
                        return [mean_value([rollout(c,baseline_guard,rows,zones,prev,admitted,tick,M,self.pressure,
                            self.design,path,rollout_cfg,regret,low,loss,self.prior_forecast,arrivals) for path in paths]) for c in candidates]
                    def passed(a,b):
                        return (comparison(b,a,2.5 if cfg.window else extra,True)
                                and (not cfg.window or b["mismatch"]<=a["mismatch"]+2.5+1e-8))
                    if horizon:
                        seed=(self.seed*1000003+tick*9176+479+73856093)%2**32
                        a,b=evaluate(self.config.samples,seed)
                        history.update(expected_default=a,expected_alternate=b)
                        selected=passed(a,b)
                        history["reason"]="planning_rejected" if not selected else "confirmed"
                        if selected:
                            a,b=evaluate(self.config.validation_samples,(seed+1357913579)%2**32)
                            history.update(confirmation_default=a,confirmation_alternate=b)
                            selected=passed(a,b)
                            if not selected:history["reason"]="validation_rejected"
                    else:
                        selected=saved>0;history["reason"]="terminal" if selected else "no_future"
                if selected:
                    chosen=other;history["accepted"]=True
                    if cfg.window:
                        self.window_until=self.window_until if continuing else tick+2
                        if continuing:history["reason"]="window_continued"
        if cfg.window and not history["accepted"]:self.window_until=-1
        actual=check_assignment(rows,zones,prev,M,chosen)
        delta=max(0,actual[4]-dstar)
        if queued:self.queue_regret+=delta
        self.total_regret=regret+delta
        score_loss=(baseline_guard["priority_optimum"]-actual[1])//100
        self.total_score_loss=loss+score_loss
        if (self.queue_regret>limit or self.total_regret>baseline_guard["cumulative_limit"]
                or score_loss<0 or score_loss>anchor_audit["loss_cap"] or self.total_score_loss>baseline_guard["cumulative_loss_limit"]):
            raise AssertionError("Queue or global mismatch budget exceeded")
        new_moves=[p for p,b in prev.items() if chosen[p]!=b]
        self.move_counts.update(new_moves)
        history.update(actual_R=actual[5],actual_D=actual[4],queue_regret_after=self.queue_regret,
                       saved_moves=f[5]-actual[5],added_mismatch=actual[4]-f[4],
                       actual_score_loss=score_loss,roster_changed=set(chosen)!=set(default),window_after=self.window_until)
        exposure=sum(max(1,by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b],0))
                     for p,b in chosen.items() if by_id[p]["zone"]!=zones[b])
        self.last_audit=dict(baseline_guard,regret=delta,cumulative_regret=self.total_regret,
                             credit=self.total_occupied-100*self.total_regret,forecast_cost=exposure,
                             raw_loss_score=score_loss,total_score_loss=self.total_score_loss,
                             candidate_path=("near_roster" if cfg.admission_epsilon is not None else "risk_face" if cfg.same_face_all else "deferred_rematch") if history["accepted"] else baseline_guard["candidate_path"],
                             churn=history)
        self.last_stats=dict(baseline_stats,churn_considered=history["considered"],churn_proposed=history["proposed"],
                             churn_accepted=history["accepted"],churn_saved_moves=history["saved_moves"],
                             total_seconds=perf_counter()-start)
        return chosen
