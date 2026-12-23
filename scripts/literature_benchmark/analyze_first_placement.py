"""Admission-cohort placement and subsequent physical transfer measures."""
from collections import Counter
from statistics import mean

import numpy as np

from evaluation import score_at


ADMISSION_GROUPS=("all_new","high_new","lower_new","protected_new","ordinary_new")
KEYS=tuple(f"{g}_{k}" for g in ADMISSION_GROUPS for k in
           ("admissions","first_match_rate","subsequent_moves","new_patient_periods","moves_per_100_admissions",
            "moves_per_100_patient_days","moved_patient_rate"))+("ordinary_mean_wait_h","ordinary_weighted_wait_h","ordinary_p90_wait_h")


def first_placement_metrics(scenario,trace):
    """Use admission-time severity, and no hidden outcome in policy decisions.

    Include transfers by newly admitted persons only after admission. Person-day
    denominators use actual observed occupied periods in the finite horizon.
    Ordinary waiting uses request-time score <4 and includes censored applicants.
    """
    patients,zones=scenario["patients"],scenario["zones"]
    prev=dict(scenario["initial"]);membership={};admissions={};totals={g:Counter() for g in ADMISSION_GROUPS}
    moved={g:set() for g in ADMISSION_GROUPS};step_hours=scenario["step_hours"]
    for step in trace:
        t=step["t"];plan=step["assignment"];old={p:b for p,b in prev.items() if p not in step["departures"]}
        for p in step["new"]:
            patient=patients[p];s=score_at(patient,t);initial=patient["scores"][0]
            groups=("all_new","high_new" if s>=4 else "lower_new",
                    "protected_new" if max(initial,s)>=4 else "ordinary_new")
            membership[p]=groups;admissions[p]=t
            for g in groups:
                totals[g]["admissions"]+=1
                totals[g]["first_matched"]+=int(zones[plan[p]]==patient["zone"])
        for p,b in plan.items():
            if p not in membership:continue
            for g in membership[p]:
                totals[g]["occupied"]+=1
                if p in old and old[p]!=b:
                    totals[g]["moves"]+=1;moved[g].add(p)
        prev=plan
    result={}
    for g,c in totals.items():
        n=c["admissions"];occupied=c["occupied"]
        result.update({g+"_admissions":n,g+"_first_match_rate":c["first_matched"]/n if n else None,
                       g+"_subsequent_moves":c["moves"],g+"_new_patient_periods":occupied,
                       g+"_moves_per_100_admissions":100*c["moves"]/n if n else None,
                       g+"_moves_per_100_patient_days":2400*c["moves"]/(step_hours*occupied) if occupied else None,
                       g+"_moved_patient_rate":len(moved[g])/n if n else None})
    ordinary=[p for p,q in patients.items() if not q["incumbent"] and q["scores"][0]<4]
    waits=[step_hours*(admissions.get(p,scenario["horizon"])-patients[p]["arrival"]) for p in ordinary]
    weighted=[step_hours*sum(1+.1*score_at(patients[p],t) for t in range(patients[p]["arrival"],admissions.get(p,scenario["horizon"]))) for p in ordinary]
    result.update(ordinary_mean_wait_h=mean(waits) if waits else None,
                  ordinary_weighted_wait_h=mean(weighted) if weighted else None,
                  ordinary_p90_wait_h=float(np.quantile(waits,.9)) if waits else None)
    return result


def placement_summary(runs):
    by_method={}
    for r in runs:by_method.setdefault(r["method"],[]).append(r["placement_metrics"])
    return {n:{k:mean(v) if v else None for k in KEYS for v in [[r[k] for r in rows if r[k] is not None]]}
            for n,rows in by_method.items()}


def paired_placement(runs,scenarios,candidate,reference):
    lookup={(r["scenario"],r["method"]):r["placement_metrics"] for r in runs}
    seeds=sorted({s["seed"] for s in scenarios.values()});draws=np.random.default_rng(20261222).integers(0,len(seeds),size=(50000,len(seeds)))
    result={}
    for metric in KEYS:
        a=[];b=[]
        for seed in seeds:
            ids=[sid for sid,s in scenarios.items() if s["seed"]==seed and lookup[sid,candidate][metric] is not None and lookup[sid,reference][metric] is not None]
            if ids:a.append(mean(lookup[sid,candidate][metric] for sid in ids));b.append(mean(lookup[sid,reference][metric] for sid in ids))
        if len(a)!=len(seeds):continue
        a,b=np.asarray(a),np.asarray(b);boot=(a-b)[draws].mean(axis=1)
        row=dict(candidate_mean=float(a.mean()),reference_mean=float(b.mean()),difference=float((a-b).mean()),
                 lower_95=float(np.quantile(boot,.05)),upper_95=float(np.quantile(boot,.95)),ci95=np.quantile(boot,[.025,.975]).tolist())
        if "moves_per_100" in metric and b.mean()>0 and np.all(b[draws].mean(axis=1)>0):
            row.update(ratio=float(a.mean()/b.mean()),ratio_upper_95=float(np.quantile(a[draws].mean(axis=1)/b[draws].mean(axis=1),.95)))
        result[metric]=row
    return result
