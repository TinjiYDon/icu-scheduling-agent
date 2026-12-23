"""Serial four-arm paired wall timings of complete multistage decisions.

The parallel arm runs the same model with a persistent 4-process forecast pool.
No solve is shared across benchmark arms, independent episodes or root ticks.
"""
from argparse import ArgumentParser
from collections import Counter
import csv
import json
import os
from pathlib import Path
from time import perf_counter

import benchmark_certified_speed as b
from certified_policy import CertifiedPolicy
from dual_policy import DualPolicy, ForecastPool
from proactive_refinement_policy import ProactivePolicy

OUT = b.ROOT/"icu_dual_speed"
NAMES = ("original","previous","single","parallel")
ORDERS = ((0,1,3,2),(1,2,0,3),(2,3,1,0),(3,0,2,1))


def run(sid,s,pool,offset,ticks,ref=None):
    z = s["zones"]
    M = s["move_budget"]
    args = b.CFG,b.pressure_for(s,b.online.DESIGN),b.online.DESIGN,b.online.MODEL,b.online.WAIT,s["seed"],s["los_knots"]
    policies = [ProactivePolicy(*args),CertifiedPolicy(*args),DualPolicy(*args),DualPolicy(*args,pool=pool)]
    a = {p:0 for p in s["initial"]}
    history = []
    plan = s["initial"]
    for t in range(ticks):
        prev = {p:i for p,i in plan.items() if a[p]+s["patients"][p]["service_steps"]>t}
        rows = b.state_rows(s,t,prev,a)
        b.visible_features(rows,s["patients"],b.online.DESIGN,a,prev,t)
        b.visible_los(rows,s["patients"])
        history.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        start_events = policies[2].certificates.copy()
        previous_events = policies[1].certificates.copy()
        order = ORDERS[(t+offset)%4]
        plans,times = {},{}
        for j in order:
            start = perf_counter()
            plans[j] = policies[j].decide(rows,z,prev,M,a,t,history)
            times[NAMES[j]] = perf_counter()-start
        plan = plans[0]
        if ref is not None and ref[t]!=plan:
            raise AssertionError("Archived beds changed")
        f = b.check_assignment(rows,z,prev,M,plan)
        old = policies[0]
        for j,p in enumerate(policies[1:],1):
            if plans[j]!=plan or b.normalized(old.last_audit)!=b.normalized(p.last_audit):
                raise AssertionError(f"Bed or audit mismatch at {sid}/{t}/{j}")
            if b.normalized(old.last_stats)!=b.normalized(p.last_stats):
                raise AssertionError(f"Forecast mismatch at {sid}/{t}/{j}")
            if (p.move_counts,p.match_loss,p.occupancy)!=(old.move_counts,old.match_loss,old.occupancy):
                raise AssertionError("Ledger mismatch")
        if policies[2].certificates!=policies[3].certificates:
            raise AssertionError("Parallel tracing differs")
        a.update({p:t for p in plan.keys()-prev.keys()})
        earlier = policies[1].certificates-previous_events
        events = policies[2].certificates-start_events
        yield dict(sid=sid,beds=len(z),layout=s["layout"],tick=t,order="".join(map(str,order)),
                   patients=len(rows),moves=f[5],miss=f[4],weight=f[1],same=1,
                   previous_tie=earlier["tie"],previous_bounded=earlier["bounded"],
                   candidates=old.last_stats["candidates"],**times,**events)


def report(rows):
    times = {k:sum(r[k] for r in rows) for k in NAMES}
    return dict(n=len(rows),times=times,
                speed={k:times["original"]/v for k,v in times.items()},
                p95={k:float(b.np.percentile([r[k] for r in rows],95)) for k in NAMES},
                faster={k:sum(r[k]<r["original"] for r in rows) for k in NAMES[1:]})


def main():
    arg = ArgumentParser()
    arg.add_argument("name")
    arg.add_argument("--beds",nargs="+",type=int,default=[160,320])
    arg.add_argument("--ticks",type=int,default=60)
    arg.add_argument("--repeats",type=int,default=2)
    arg.add_argument("--workers",type=int,default=4)
    arg.add_argument("--seed",type=int,default=20261222)
    args = arg.parse_args()
    if os.environ.get("PYTHONHASHSEED")!="0":
        raise ValueError("Use PYTHONHASHSEED=0 for the frozen tie rule")
    folder = OUT/args.name
    folder.mkdir(exist_ok=False,parents=True)
    meta = b.protocol(args)
    for name in ("dual_policy","dual_waiting","terminal_projection","benchmark_dual_speed","dual_checks"):
        meta["files"][name] = b.sha(b.HERE/(name+".py"))
    b.online.init()
    warm = b.stress(40,10,"equal")
    start = perf_counter()
    rows = []
    with ForecastPool(b.online.DESIGN,b.online.WAIT,args.workers) as pool:
        list(run("warm",warm,pool,0,6))
        meta["initialization_and_four_arm_warmup_seconds"] = perf_counter()-start
        for j in range(args.repeats):
            for beds in (args.beds[::-1] if j%2 else args.beds):
                layout = "proportional" if j%2 else "equal"
                sid = f"stress-{beds}-{j}"
                s = b.stress(beds,args.seed+beds*1000+j,layout)
                meta["inputs"][sid] = dict(seed=s["seed"],sha256=b.scenario_digest(s),
                                           profiles=len(s["patients"]),layout=layout)
                result = []
                with (folder/(sid+".jsonl")).open("x",encoding="utf-8") as log:
                    for row in run(sid,s,pool,j,args.ticks):
                        result.append(row)
                        print(json.dumps(row),file=log,flush=True)
                        if len(result)%15==0 or len(result)==args.ticks:
                            r = report(result)
                            print(sid,len(result),[round(r["times"][k],3) for k in NAMES],
                                  [round(r["speed"][k],3) for k in NAMES[1:]],flush=True)
                meta["cases"][sid] = report(result)
                rows.extend(result)
                meta["aggregate"] = report(rows)
                meta["sizes"] = {k:report([r for r in rows if r["beds"]==k]) for k in set(r["beds"] for r in rows)}
                with (folder/"paired.csv").open("w",encoding="utf-8",newline="") as stream:
                    fields = list(dict.fromkeys(k for r in rows for k in r))
                    writer = csv.DictWriter(stream,fieldnames=fields,restval=0)
                    writer.writeheader()
                    writer.writerows(rows)
                (folder/"summary.json").write_text(json.dumps(meta,indent=2),encoding="utf-8")
    print(meta["aggregate"],flush=True)


if __name__=="__main__":
    main()

