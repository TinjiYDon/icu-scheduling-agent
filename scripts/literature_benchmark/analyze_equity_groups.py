"""Group-specific transfer and placement outcomes derived from realized assignments."""
from collections import Counter
from statistics import mean

import numpy as np

from evaluation import score_at


GROUPS=("current_high","current_lower","protected","unprotected")
GROUP_METRICS=tuple(f"{group}_{metric}" for group in GROUPS for metric in ("move_rate","matching_rate","moves","occupied"))


def group_metrics(scenario,trace):
    zones=scenario["zones"]
    prev=dict(scenario["initial"])
    totals={g:Counter() for g in GROUPS}
    for step in trace:
        a=step["assignment"]
        old={p:b for p,b in prev.items() if p not in step["departures"]}
        for p,b in a.items():
            patient=scenario["patients"][p]
            score=score_at(patient,step["t"])
            groups=("current_high" if score>=4 else "current_lower",
                    "protected" if max(score,patient["scores"][0])>=4 else "unprotected")
            for group in groups:
                c=totals[group]
                c["occupied"]+=1
                c["matched"]+=int(zones[b]==patient["zone"])
                c["moves"]+=int(p in old and old[p]!=b)
        prev=a
    metrics={}
    for group,c in totals.items():
        metrics[f"{group}_occupied"]=c["occupied"]
        metrics[f"{group}_moves"]=c["moves"]
        metrics[f"{group}_move_rate"]=1200*c["moves"]/c["occupied"] if c["occupied"] else None
        metrics[f"{group}_matching_rate"]=c["matched"]/c["occupied"] if c["occupied"] else None
    return metrics


def group_summary(runs):
    rows={}
    for r in runs:rows.setdefault(r["method"],[]).append(r["group_metrics"])
    return {name:{k:mean(values) if values else None for k in GROUP_METRICS
                  for values in [[m[k] for m in ms if m[k] is not None]]} for name,ms in rows.items()}


def paired_groups(runs,scenarios,candidate,reference):
    lookup={(r["scenario"],r["method"]):r["group_metrics"] for r in runs}
    seeds=sorted({s["seed"] for s in scenarios.values()})
    draws=np.random.default_rng(20261222).integers(0,len(seeds),size=(50000,len(seeds)))
    result={}
    for metric in GROUP_METRICS:
        a=[];b=[]
        for seed in seeds:
            ids=[sid for sid,s in scenarios.items() if s["seed"]==seed
                 and lookup[sid,candidate][metric] is not None and lookup[sid,reference][metric] is not None]
            if ids:
                a.append(mean(lookup[sid,candidate][metric] for sid in ids))
                b.append(mean(lookup[sid,reference][metric] for sid in ids))
        if len(a)!=len(seeds):continue
        a,b=np.asarray(a),np.asarray(b);dif=a-b;boot=dif[draws].mean(axis=1)
        row=dict(candidate_mean=float(a.mean()),reference_mean=float(b.mean()),difference=float(dif.mean()),
                 lower_95=float(np.quantile(boot,.05)),upper_95=float(np.quantile(boot,.95)),
                 ci95=np.quantile(boot,[.025,.975]).tolist())
        if metric.endswith("_move_rate") and b.mean()>0 and np.all(b[draws].mean(axis=1)>0):
            row.update(ratio=float(a.mean()/b.mean()),ratio_upper_95=float(np.quantile(a[draws].mean(axis=1)/b[draws].mean(axis=1),.95)))
        result[metric]=row
    return result
