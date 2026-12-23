"""Finite-horizon stochastic policy improvement on the strict-pressure frontier.

Every continuation is evaluated with the original adaptive pressure policy,
using only observations revealed at its synthetic decision times. This is a
sample-average rollout, rather than an exact full-tree optimizer at scale.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import mean
from time import perf_counter

from evaluation import check_assignment, state_rows
from multistage_frontier import generate_candidates
from multistage_forecast import sample_paths
from pressure_exact import PressureGuardedPolicy
from run_stability_benchmark import CONFIGS, HIGH, group


@dataclass(frozen=True)
class RolloutConfig:
    horizon: int = 3             # number of future periods, in addition to current period
    samples: int = 4
    variants: int = 2            # extra candidate representatives per frontier point
    primary: str = "wait"        # wait or moves first, subject to the other forecast guards
    full_frontier: bool = True


METRICS = ("weighted_wait", "ordinary_wait", "initial_high_wait", "current_high_wait",
           "moves", "mismatch", "occupied", "new_admissions", "terminal_wait")


def visible_features(rows, patients, design, admitted, previous, tick):
    """Copy only information observable through the current tick."""
    for r in rows:
        p = r["pid"]
        initial = patients[p]["scores"][0]
        elapsed = min(6, max(0, tick-r["arrival"]))
        r["initial_score"] = initial
        r["scores_seen"] = list(patients[p]["scores"][:elapsed+1])
        spent = min(59,tick-admitted[p]) if p in previous else 0
        r["remaining_est_steps"] = design["forecast"][group(initial)][spent]


def one_period(rows, zones, previous, assignment, pressure):
    waiting = [r for r in rows if r["pid"] not in assignment]
    weighted = sum(2*r["W"] for r in waiting)/1000
    initial_high = 2*sum(r["initial_score"]>=HIGH for r in waiting)
    current_high = 2*sum(r["score"]>=HIGH for r in waiting)
    moves = sum(assignment[p]!=b for p,b in previous.items())
    lookup = {r["pid"]: r for r in rows}
    mismatch = sum(lookup[p]["zone"]!=zones[b] for p,b in assignment.items())
    return dict(weighted_wait=weighted,ordinary_wait=2*len(waiting),initial_high_wait=initial_high,
                current_high_wait=current_high,moves=moves,mismatch=mismatch,occupied=len(assignment),
                new_admissions=len(set(assignment)-set(previous)),terminal_wait=weighted)


def rollout_value(candidate, guard, rows, zones, previous, admitted, tick, M, pressure, design, path, horizon, old_loss):
    """Cost of one candidate followed by the fixed, observation-dependent reference policy."""
    assignment = candidate["assignment"]
    total = one_period(rows,zones,previous,assignment,pressure)
    a = {**admitted,**{p:tick for p in set(assignment)-set(previous)}}
    policy = PressureGuardedPolicy(CONFIGS["budget_010"],pressure,"pressure_queue")
    policy.total_occupied = guard["cumulative_occupied"]
    policy.total_regret = old_loss+candidate["regret"]
    patients = path["patients"]
    for h in range(tick+1,tick+horizon+1):
        prev = {p:b for p,b in assignment.items() if a[p]+patients[p]["service_steps"]>h}
        visible = state_rows(path,h,prev,a)
        visible_features(visible,patients,design,a,prev,h)
        assignment = policy(visible,zones,prev,M)
        value = one_period(visible,zones,prev,assignment,pressure)
        for key in METRICS[:-1]:
            total[key]+=value[key]
        total["terminal_wait"]=value["terminal_wait"]
        a.update({p:h for p in set(assignment)-set(prev)})
    return total


def mean_value(values):
    result={k:mean(v[k] for v in values) for k in METRICS}
    result["mismatch_rate"]=sum(v["mismatch"] for v in values)/max(1,sum(v["occupied"] for v in values))
    # A one-period terminal queue penalty protects against postponement to the end of the horizon.
    result["queue_value"]=result["weighted_wait"]+result["terminal_wait"]
    return result


def safeguarded(candidate, reference):
    # Point guards in the *forecast* distribution. They do not imply realized noninferiority.
    eps=1e-8
    return (candidate["queue_value"]<=reference["queue_value"]+eps
            and candidate["moves"]<=reference["moves"]+eps
            and candidate["initial_high_wait"]<=reference["initial_high_wait"]+eps
            and candidate["current_high_wait"]<=reference["current_high_wait"]+eps
            and candidate["mismatch_rate"]<=reference["mismatch_rate"]+.0025+eps
            and candidate["new_admissions"]>=reference["new_admissions"]-eps)


def rank_value(value, config):
    if config.primary=="moves":
        return (value["moves"],value["queue_value"],value["mismatch_rate"])
    if config.primary=="balanced":
        return (value["queue_value"]+2*value["moves"],value["mismatch_rate"],value["moves"])
    return (value["queue_value"],value["moves"],value["mismatch_rate"])


class MultistagePolicy:
    def __init__(self,config,pressure,design,forecast,seed):
        self.config=config
        self.pressure=pressure
        self.design=design
        self.forecast=forecast
        self.seed=seed
        self.total_occupied=0
        self.total_regret=0
        self.last_audit=None
        self.last_stats=None

    def decide(self,rows,zones,previous,M,admitted,tick,arrivals_history):
        start=perf_counter()
        seed=(self.seed*1000003+tick*9176+479)%2**32
        candidates,guard=generate_candidates(rows,zones,previous,M,self.pressure,self.total_occupied,self.total_regret,
                                              seed=seed,variants=self.config.variants)
        reference=candidates[0]
        if not self.config.full_frontier:
            candidates=[a for a in candidates if (a["R"],a["D"])==(reference["R"],reference["D"])]
        selected=0
        values=[]
        if len(candidates)>1 and self.config.horizon>0:
            paths=sample_paths(rows,previous,admitted,tick,arrivals_history,self.config.horizon,self.config.samples,
                               seed,self.forecast,beds=len(zones))
            for cand in candidates:
                values.append(mean_value([rollout_value(cand,guard,rows,zones,previous,admitted,tick,M,self.pressure,
                                                        self.design,path,self.config.horizon,self.total_regret)
                                          for path in paths]))
            best=rank_value(values[0],self.config)
            for i,value in enumerate(values[1:],1):
                score=rank_value(value,self.config)
                if safeguarded(value,values[0]) and score<best:
                    selected,best=i,score
        candidate=candidates[selected]
        assignment=candidate["assignment"]
        f=check_assignment(rows,zones,previous,M,assignment)
        if f[1]!=guard["priority_optimum"] or f[4]!=candidate["D"] or f[5]!=candidate["R"]:
            raise AssertionError("Multistage physical objectives disagree")
        self.total_occupied=guard["cumulative_occupied"]
        self.total_regret+=candidate["regret"]
        if not 0<=self.total_regret<=guard["cumulative_limit"]:
            raise AssertionError("Matching budget violated")
        self.last_audit={**guard,"regret":candidate["regret"],"cumulative_regret":self.total_regret,
                         "forecast_cost":candidate["H"],"ref_D":reference["D"],"ref_R":reference["R"],
                         "ref_regret":reference["regret"],"credit":self.total_occupied-100*self.total_regret}
        self.last_stats=dict(candidates=len(candidates),chosen=selected,changed=assignment!=reference["assignment"],
                             budget_changed=candidate["regret"]!=reference["regret"],forecast_evaluated=bool(values),
                             expected_reference=values[0] if values else None,expected_chosen=values[selected] if values else None,
                             duration_seconds=perf_counter()-start)
        return assignment
