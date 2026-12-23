"""Development experiments on the fourteenth, previously evaluated cohort."""
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from time import perf_counter
from statistics import mean
import argparse
import json

import run_joint_online as online
from ward_competition_data import OUT, HERE, sha, development
from ward_competition import RULES,rollout
from ward_return_policy import OPTIONS
from run_joint_windows import materialize,metrics


def run_one(sid,s,ref,names):
    cache = {}
    row = dict(id=sid,seed=s["seed"],layout=s["layout"],
               base=metrics(s,materialize(s,ref)),arms={})
    for name in names:
        try:
            r = rollout(s,ref,name,online.MODEL,cache)
        except RuntimeError as error:
            if not isinstance(error.args[0],tuple):
                raise
            row["arms"][name] = dict(failed=error.args[0])
            continue
        r["metrics"] = metrics(s,materialize(s,r["assignments"]))
        row["arms"][name] = r
    return row


def report(rows):
    for layout in ("equal","proportional"):
        group = [r for r in rows if r["layout"]==layout]
        if not group:
            continue
        for name in ["base",*group[0]["arms"]]:
            valid = [r for r in group if name=="base" or "failed" not in r["arms"][name]]
            values = [r["base"] if name=="base" else r["arms"][name]["metrics"] for r in valid]
            print("failures",len(group)-len(valid),"paired reference",sum(r["base"]["moves"] for r in valid),flush=True)
            print(layout,name,sum(v["moves"] for v in values),
                  [round(mean(v[k] for v in values),5) for k in
                  ("moves_per_100_patient_days","current_high_move_rate","unprotected_move_rate",
                   "current_high_matching_rate","unprotected_matching_rate","matching_rate")],
                  sum(e["changed"] for r in valid for e in r["arms"].get(name,{}).get("events",[])),flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("label")
    parser.add_argument("--methods",nargs="+",default=list(OPTIONS),choices=RULES|OPTIONS)
    parser.add_argument("--workers",type=int,default=8)
    parser.add_argument("--seeds",type=int,default=24)
    args = parser.parse_args()
    start = perf_counter()
    result = []
    path = OUT/(args.label+".jsonl")
    header = dict(methods=args.methods,source={n:sha(HERE/n) for n in
                 ("ward_competition.py","ward_return_policy.py","run_ward_development.py","ward_competition_data.py")})
    with ProcessPoolExecutor(max_workers=args.workers,initializer=online.init) as pool, path.open("x") as f:
        f.write(json.dumps(header)+"\n")
        tasks = [pool.submit(run_one,sid,s,ref,args.methods) for sid,s,ref in development()
                 if s["seed"]%100<=args.seeds]
        for future in as_completed(tasks):
            row = future.result()
            f.write(json.dumps(row,separators=(",",":"))+"\n")
            f.flush()
            result.append(row)
            if len(result)%8==0:
                print(len(result),round(perf_counter()-start,1),flush=True)
    report(result)


if __name__=="__main__":
    main()

