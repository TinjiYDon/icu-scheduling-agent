"""Common scenario generator, rolling execution and policy-neutral evaluation.

The records are anonymized clinical score profiles embedded into synthetic
arrival/service trajectories. This is a simulation, not an observed ICU queue.
"""
from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
from pathlib import Path
from statistics import mean
from time import perf_counter

import numpy as np

from exact import _assign_beds, evaluate


STEP_HOURS = 2
HORIZON = 12
ZONE_NAMES = ("CCU", "ISO", "MICU", "NICU", "SICU")


def load_profiles(path, original):
    data=json.loads(path.read_text(encoding="utf-8"))
    grouped={p["pid"]:{"zone":p["preferred_zone" if original else "zone"],"scores":{}}
             for p in data["patients"]}
    # The expanded audit identifies E026's historical ward fallback as occurring
    # after the reference h24. Use only the same-source development cohort to
    # assign this otherwise unknown simulated preference. The value is SICU
    # (5 of the 10 development ward-only profiles) and equals the previously
    # recorded mapping, so saved scenario inputs are unchanged.
    if not original and "E026" in grouped:
        dev_path=Path(__file__).resolve().parents[3]/"output"/"icu_case_30_20_20261112"/"mixed_cohort.json"
        dev=json.loads(dev_path.read_text(encoding="utf-8"))
        counts=Counter(p["preferred_zone"] for p in dev["patients"] if p["source"]=="ward-only hospital admission")
        if not counts:
            raise ValueError("Missing source-matched development preferences")
        grouped["E026"]["zone"]=min(counts,key=lambda z:(-counts[z],z))
    for s in data["snapshots"]:
        if s["source_hour"]>s["hour"]:
            raise AssertionError("Future clinical information in input")
        grouped[s["pid"]]["scores"][(s["hour"]-24)//2]=s["score"]
    profiles=[]
    for value in grouped.values():
        if sorted(value["scores"])!=list(range(7)):
            raise AssertionError("Incomplete score trajectory")
        scores=[value["scores"][t] for t in range(7)]
        if not all(isinstance(s,int) and 0<=s<=12 for s in scores):
            raise AssertionError("Invalid score range")
        profiles.append({"zone":value["zone"],"scores":scores})
    return profiles


def scenario_digest(scenario):
    return hashlib.sha256(json.dumps(scenario,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def make_scenario(profiles, seed, levels, *, beds=20, horizon=HORIZON):
    """Select profiles without replacement within each scenario; synthetic service times.

    The synthetic service estimate is a deterministic input based on the first
    score. The hidden realized duration adds a seeded independent +/-2-step
    perturbation; it is revealed only via discharge events. The relationship is
    an experimental assumption, not a clinical LOS prediction.
    """
    rng=random.Random(seed)
    if beds%len(ZONE_NAMES):
        raise ValueError("Equal-capacity five-zone pilot requires a multiple of five beds")
    per=beds//len(ZONE_NAMES)
    zones={g*per+j+1:z for g,z in enumerate(ZONE_NAMES) for j in range(per)}
    initial_count=beds//2
    n_new={"low":14,"medium":19,"high":25}[levels]*beds//10
    if initial_count+n_new>len(profiles):
        raise ValueError("Not enough profiles for without-replacement scenario")
    selected=rng.sample(list(profiles),initial_count+n_new)
    ranks=rng.sample(range(1,len(selected)+1),len(selected))
    patients={}
    initial_zones={}
    for index, (profile,rank) in enumerate(zip(selected,ranks)):
        pid=f"P{rank:03d}"
        first=profile["scores"][0]
        estimate=4+first//3
        duration=max(1,estimate+rng.choice((-2,-1,0,1,2)))
        incumbent=index<initial_count
        # Burst across the first three steps; later arrivals spread over the horizon.
        arrival=0 if incumbent else (rng.randrange(min(3,horizon)) if rng.random()<.35 else rng.randrange(horizon))
        patients[pid]=dict(pid=pid,rank=rank,zone=profile["zone"],scores=profile["scores"],
                           arrival=arrival,estimate=estimate,service_steps=duration,incumbent=incumbent)
        if incumbent:
            initial_zones[pid]=None
    remaining=Counter(zones.values())
    for pid in sorted(initial_zones):
        pref=patients[pid]["zone"]
        if remaining[pref]>0:
            initial_zones[pid]=pref
            remaining[pref]-=1
    for pid in sorted(initial_zones):
        if initial_zones[pid] is None:
            target=next(g for g in sorted(remaining) if remaining[g]>0)
            initial_zones[pid]=target
            remaining[target]-=1
    initial=_assign_beds(initial_zones,zones,{})
    offered=sum(p["service_steps"] for p in patients.values() if not p["incumbent"])/(beds*horizon)
    return dict(seed=seed,level=levels,zones=zones,patients=patients,initial=initial,horizon=horizon,
                step_hours=STEP_HOURS,offered_load=offered,application_count=n_new)


def score_at(patient, t):
    elapsed=max(0,t-patient["arrival"])
    return patient["scores"][min(elapsed,len(patient["scores"])-1)]


def state_rows(scenario, t, previous, admitted):
    rows=[]
    for pid,row in scenario["patients"].items():
        waiting=pid not in admitted and not row["incumbent"] and row["arrival"]<=t
        if pid not in previous and not waiting:
            continue
        score=score_at(row,t)
        # Only information available at the current decision is supplied to policies.
        spent=t-admitted[pid] if pid in previous else 0
        rows.append(dict(pid=pid,rank=row["rank"],zone=row["zone"],score=score,W=1000+100*score,
                         arrival=row["arrival"], wait_steps=max(0,t-row["arrival"]) if waiting else 0,
                         estimated_los_steps=row["estimate"], remaining_est_steps=max(1,row["estimate"]-spent)))
    return sorted(rows,key=lambda r:r["rank"])


def greedy_policy(rows,zones,previous,max_moves,*,by_score=True):
    """Locked incumbents, FCFS or score priority, maximal matching of selected set."""
    assignment=dict(previous)
    free=set(zones)-set(previous.values())
    ordered=sorted((p for p in rows if p["pid"] not in previous),
                   key=lambda p:(-p["W"] if by_score else 0,p["arrival"],p["rank"]))[:len(free)]
    for row in ordered:
        matching=[b for b in sorted(free) if zones[b]==row["zone"]]
        if matching:
            b=matching[0]
            assignment[row["pid"]]=b
            free.remove(b)
    for row,b in zip((r for r in ordered if r["pid"] not in assignment),sorted(free)):
        assignment[row["pid"]]=b
    return assignment


def check_assignment(rows,zones,previous,M,assignment):
    """Independent safety validator, returns the actual six objective values."""
    ids={r["pid"] for r in rows}
    if set(assignment)-ids or set(assignment.values())-set(zones):
        raise AssertionError("Unknown patient or bed")
    if len(set(assignment.values()))!=len(assignment) or not set(previous)<=set(assignment):
        raise AssertionError("Double booking or removal of an incumbent")
    if len(assignment)!=min(len(ids),len(zones)):
        raise AssertionError("Maximal occupancy constraint was violated")
    f=evaluate(rows,zones,assignment,previous)
    if f[5]>M:
        raise AssertionError("Move budget exceeded")
    return f


def simulate(scenario, policy, M, high_threshold):
    previous=dict(scenario["initial"])
    admitted={p:0 for p in previous}
    trace=[]
    for t in range(scenario["horizon"]):
        departures=[p for p in previous if admitted[p]+scenario["patients"][p]["service_steps"]<=t]
        previous={p:b for p,b in previous.items() if p not in departures}
        rows=state_rows(scenario,t,previous,admitted)
        start=perf_counter()
        fallback=None
        try:
            # The policy receives no service_steps or future trajectory data.
            assignment=policy(rows,scenario["zones"],previous,M)
        except RuntimeError as e:
            fallback=str(e)
            assignment=greedy_policy(rows,scenario["zones"],previous,M)
        elapsed=perf_counter()-start
        f=check_assignment(rows,scenario["zones"],previous,M,assignment)
        new=sorted(set(assignment)-set(previous))
        for p in new:
            if p in admitted:
                raise AssertionError("Previously discharged patient re-admitted")
            admitted[p]=t
        trace.append(dict(t=t,assignment=assignment,f=f,new=new,departures=sorted(departures),
                          fallback=fallback,runtime_seconds=elapsed))
        previous=dict(assignment)
    metrics=evaluate_trace(scenario,trace,M,high_threshold)
    return dict(metrics=metrics, trace=trace)


def evaluate_trace(scenario,trace,M,high_threshold):
    """Rebuild the trajectory from hidden events and saved assignments; validate, then score."""
    zones=scenario["zones"]
    patients=scenario["patients"]
    horizon=scenario["horizon"]
    hours=scenario["step_hours"]
    if len(trace)!=horizon:
        raise AssertionError("Wrong trace length")
    new_ids={p for p in patients if not patients[p]["incumbent"]}
    N=len(new_ids)
    if N==0:
        raise ValueError("Pilot requires at least one new application")
    prev=dict(scenario["initial"])
    admitted={p:0 for p in prev}
    departed=set()
    weighted_wait=0
    wait_hours=0
    occupied=0
    mismatch=0
    mismatch_new=0
    moves=0
    moved_people=set()
    sum_service=0
    for t,step in enumerate(trace):
        if step["t"]!=t:
            raise AssertionError("Wrong decision clock")
        due={p for p in prev if admitted[p]+patients[p]["service_steps"]<=t}
        if due!=set(step["departures"]) or due & departed:
            raise AssertionError("Discharge does not follow patient's service clock")
        departed|=due
        prev={p:b for p,b in prev.items() if p not in due}
        rows=state_rows(scenario,t,prev,admitted)
        assignment=step["assignment"]
        f=check_assignment(rows,zones,prev,M,assignment)
        if f!=step["f"]:
            raise AssertionError("Saved per-step objective mismatch")
        arrivals=set(assignment)-set(prev)
        if arrivals!=set(step["new"]) or arrivals & set(admitted):
            raise AssertionError("Incorrect admission event")
        for p in arrivals:
            admitted[p]=t
            mismatch_new+=int(zones[assignment[p]]!=patients[p]["zone"])
        waiting={p for p in new_ids if p not in admitted and patients[p]["arrival"]<=t}
        pending={p for p in new_ids if patients[p]["arrival"]>t}
        sets=[set(assignment),departed,waiting,pending]
        if set.union(*sets)!=set(patients) or sum(map(len,sets))!=len(patients):
            raise AssertionError("Patient conservation failed")
        weighted_wait+=hours*sum((1000+100*score_at(patients[p],t))/1000 for p in waiting)
        wait_hours+=hours*len(waiting)
        occupied+=f[0]*hours
        mismatch+=f[4]*hours
        moves+=f[5]
        moved_people|={p for p,b in prev.items() if b!=assignment[p]}
        sum_service+=f[1]*hours/1000
        prev=assignment
    waits={p:hours*(admitted.get(p,horizon)-patients[p]["arrival"]) for p in new_ids}
    if abs(sum(waits.values())-wait_hours)>1e-9:
        raise AssertionError("Individual and queue-area wait disagree")
    admitted_new=new_ids & set(admitted)
    highs={p for p in new_ids if patients[p]["scores"][0]>=high_threshold}
    followed={p for p in highs if patients[p]["arrival"]+3<horizon}
    high_wait=[waits[p] for p in highs]
    rate=lambda numerator,denominator: numerator/denominator if denominator else None
    metrics=dict(weighted_wait_h_per_applicant=weighted_wait/N,mean_wait_h=mean(waits.values()),
                 p90_wait_h=float(np.quantile(list(waits.values()),.9)),
                 high_count=len(highs),high_followed_count=len(followed),
                 high_mean_wait_h=mean(high_wait) if high_wait else None,
                 high_p90_wait_h=float(np.quantile(high_wait,.9)) if high_wait else None,
                 high_6h_rate=rate(sum(p in admitted and admitted[p]-patients[p]["arrival"]<=3 for p in followed),len(followed)),
                 admitted_count=len(admitted_new),admission_rate=len(admitted_new)/N,
                 pending_at_end=N-len(admitted_new),
                 matching_rate=1-mismatch/occupied if occupied else None,
                 admission_matching_rate=1-mismatch_new/len(admitted_new) if admitted_new else None,
                 mismatch_patient_h=mismatch,occupied_patient_h=occupied,
                 moves=moves,moved_patients=len(moved_people),moves_per_100_patient_days=rate(2400*moves,occupied),
                 occupancy=rate(occupied,len(zones)*horizon*hours),served_weight_h=sum_service,
                 wait_patient_h=wait_hours,fallback_count=sum(step["fallback"] is not None for step in trace),
                 mean_decision_ms=mean(step["runtime_seconds"] for step in trace)*1000,
                 total_decision_s=sum(step["runtime_seconds"] for step in trace),violations=0)
    # Predeclared illustrative composite: same documented anchors for all arms.
    # 2.2 * observation hours is a physical upper bound on per-applicant weighted wait.
    # A move rate of 100 per 100 occupied patient-days is a descriptive stress anchor.
    z=[1-min(1,metrics["weighted_wait_h_per_applicant"]/(2.2*horizon*hours)),metrics["admission_rate"],
       metrics["matching_rate"],1-min(1,metrics["moves_per_100_patient_days"]/100) if occupied else None]
    scores={"equal":[.25,.25,.25,.25],"waiting":[.55,.15,.2,.1],"matching":[.25,.15,.5,.1],
            "stability":[.25,.15,.15,.45]}
    metrics["score_components"]=z
    metrics["composite"]= {name:100*sum(a*b for a,b in zip(z,weight)) if None not in z else None
                          for name,weight in scores.items()}
    return metrics


def check_microcase():
    """Manually calculable two-step example verifies censored weighted wait and moves."""
    s=dict(zones={1:"MICU"},initial={"I":1},horizon=2,step_hours=2,patients={
        "I":dict(pid="I",rank=1,zone="MICU",scores=[0]*7,arrival=0,estimate=1,service_steps=1,incumbent=True),
        "A":dict(pid="A",rank=2,zone="MICU",scores=[0]*7,arrival=0,estimate=2,service_steps=2,incumbent=False),
        "B":dict(pid="B",rank=3,zone="SICU",scores=[2]*7,arrival=0,estimate=2,service_steps=2,incumbent=False)})
    got=simulate(s,greedy_policy,0,2)["metrics"]
    # both wait 2h initially, B is admitted next step, A waits 4h censored.
    assert abs(got["weighted_wait_h_per_applicant"]-3.2)<1e-9
    assert got["wait_patient_h"]==6 and got["admission_rate"]==.5
    assert got["matching_rate"]==.5 and got["moves"]==0
    assert got["occupied_patient_h"]==4
    return got
