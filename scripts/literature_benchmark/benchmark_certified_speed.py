"""Paired exactness and speed checks for place300_dyn4. Run serially."""
import argparse
import csv
import json
import os
import platform
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np
import ortools
import run_joint_online as online
from clinical_los_policy import visible_los
from certified_policy import CertifiedPolicy
from evaluation import check_assignment, state_rows, scenario_digest
from multistage_policy import visible_features
from proactive_refinement_policy import ProactivePolicy, ProactiveConfig
from run_stability_benchmark import make_scenario, pressure_for
from ward_competition_data import ROOT, PRIOR, OUT, load, sha, development

OUTPUT = ROOT / "icu_certified_speed"
CFG = ProactiveConfig(300,"placement",4)
HERE = Path(__file__).resolve().parent


def normalized(a):
    if isinstance(a,dict):
        return {k:normalized(v) for k,v in a.items()
                if k not in ("solver","duration_seconds","total_seconds")}
    return a


def paired(solvers, inputs, reverse):
    times = [0.,0.]
    plans = [None,None]
    for j in ((1,0) if reverse else (0,1)):
        start = perf_counter()
        plans[j] = solvers[j](*inputs)
        times[j] = perf_counter()-start
    if plans[0]!=plans[1]:
        raise AssertionError("Physical beds differ")
    return plans[0],dict(old=times[0],new=times[1],order="BA" if reverse else "AB")


def episode(sid, s, reference=None, reverse=False, steps=60):
    z = s["zones"]
    M = s["move_budget"]
    policies = [cls(CFG,pressure_for(s,online.DESIGN),online.DESIGN,online.MODEL,online.WAIT,
                    s["seed"],s["los_knots"]) for cls in (ProactivePolicy,CertifiedPolicy)]
    admitted = {p:0 for p in s["initial"]}
    arrivals = []
    plan = s["initial"]
    rows_out = []
    for t in range(steps):
        prev = {p:b for p,b in plan.items() if admitted[p]+s["patients"][p]["service_steps"]>t}
        rows = state_rows(s,t,prev,admitted)
        visible_features(rows,s["patients"],online.DESIGN,admitted,prev,t)
        visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        old_counts = policies[1].certificates.copy()
        plan,times = paired([p.decide for p in policies],(rows,z,prev,M,admitted,t,arrivals),
                            (t+int(reverse))%2)
        if reference is not None and plan!=reference[t]:
            raise AssertionError("Archived reference differs")
        f = check_assignment(rows,z,prev,M,plan)
        a,b = policies
        if normalized(a.last_audit)!=normalized(b.last_audit) or normalized(a.last_stats)!=normalized(b.last_stats):
            raise AssertionError(f"Audit or forecast differs at {sid}/{t}")
        if a.move_counts!=b.move_counts or a.occupancy!=b.occupancy or a.match_loss!=b.match_loss:
            raise AssertionError("Cumulative ledgers differ")
        record = dict(sid=sid,beds=len(z),layout=s["layout"],tick=t,patients=len(rows),
                      priority=f[1],moves=f[5],mismatch=f[4],candidates=a.last_stats["candidates"],
                      same=1,**times,**(b.certificates-old_counts))
        rows_out.append(record)
        admitted.update({p:t for p in plan.keys()-prev.keys()})
    return rows_out


def stress(beds,seed,layout):
    pool = load(PRIOR/"independent"/"sealed_test_profiles.json")["profiles"]
    predictions = load(OUT/"development_cdf.json")
    s = make_scenario(pool,online.DESIGN,seed=seed,beds=beds,level="surge",layout=layout)
    s["los_knots"] = predictions["knots"]
    for p in s["patients"].values():
        p["clinical_cdf"],p["score_cdf"] = predictions["predictions"][p["profile_id"]]
    return s


def report(rows):
    old,new = (sum(r[k] for r in rows) for k in ("old","new"))
    return dict(n=len(rows),old=round(old,6),new=round(new,6),speed=round(old/new,4),
                median_ratio=round(median(r["old"]/r["new"] for r in rows),4),
                faster=sum(r["new"]<r["old"] for r in rows),
                old_p95=round(float(np.percentile([r["old"] for r in rows],95)),6),
                new_p95=round(float(np.percentile([r["new"] for r in rows],95)),6))


def save(rows,folder,metadata):
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with (folder/"paired.csv").open("w",encoding="utf-8",newline="") as stream:
        writer = csv.DictWriter(stream,fieldnames=fields,restval=0)
        writer.writeheader()
        writer.writerows(rows)
    groups = defaultdict(list)
    for r in rows:
        groups[r["beds"]].append(r)
    data = dict(metadata,aggregate=report(rows),by_beds={k:report(v) for k,v in groups.items()})
    (folder/"summary.json").write_text(json.dumps(data,indent=2),encoding="utf-8")


def protocol(args):
    scripts = ["certified_policy","certified_waiting","certified_placement","benchmark_certified_speed",
               "waiting_model","pressure_exact","balanced_proactive_solver","balanced_roster_solver",
               "clinical_los_policy","proactive_refinement_policy","multistage_policy_v2","multistage_frontier",
               "churn_roster_solver","run_stability_benchmark","evaluation"]
    return dict(args=vars(args),python=sys.version,ortools=ortools.__version__,numpy=np.__version__,
                platform=platform.platform(),cpu=platform.processor(),seed=os.getenv("PYTHONHASHSEED"),
                inputs={},cases={},files={p:sha(HERE/(p+".py")) for p in scripts})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("--beds",nargs="+",type=int,default=[40,80,160,320])
    parser.add_argument("--repeats",type=int,default=2)
    parser.add_argument("--steps",type=int,default=60)
    parser.add_argument("--seed",type=int,default=20261222)
    args = parser.parse_args()
    output = OUTPUT/args.name
    output.mkdir(exist_ok=False,parents=True)
    info = protocol(args)
    online.init()
    archive = {}
    for sid,s,ref in development():
        archive.setdefault((len(s["zones"]),s["layout"]),[]).append((sid,s,ref))
    episode("warm",stress(40,10,"equal"),steps=16)
    rows = []
    for j in range(args.repeats):
        for beds in (args.beds if j%2==0 else args.beds[::-1]):
            layout = "proportional" if j%2 and beds!=40 else "equal"
            known = archive.get((beds,layout),[])
            if j<len(known):
                sid,s,ref = known[j]
            else:
                sid = f"stress-{beds}-{j}"
                s = stress(beds,args.seed+1000*beds+j,layout)
                ref = None
            info["inputs"][sid] = dict(sha256=scenario_digest(s),profiles=len(s["patients"]),
                                        seed=s["seed"],archived=ref is not None,layout=layout)
            result = episode(sid,s,ref,reverse=j%2,steps=args.steps)
            info["cases"][sid] = report(result)
            rows.extend(result)
            save(rows,output,info)
            print(sid,report(result),flush=True)
    print("all",report(rows),flush=True)


if __name__=="__main__":
    main()

