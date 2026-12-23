"""Paired rolling execution. Only reuse a current archived action while states agree."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from clinical_los_policy import visible_los
from evaluation import check_assignment, simulate
from joint_window_policy import JointPolicy, RULES
from multistage_policy import visible_features
from multistage_policy_v2 import severe
from multistage_forecast_v2 import load_training_forecast_v2
from pressure_exact import PressureGuardedPolicy
from recourse_archive import ARCHIVE, BASE, archived, load, sha
from run_joint_windows import OUT, metrics
from run_stability_benchmark import pressure_for
from stability_model import GuardConfig
import run_multistage as legacy

DESIGN=load(ARCHIVE/"protocol.json")["design"]
WAIT=load(legacy.DEV.parent/"protocol.json")["forecast"]
MODEL=None


def init():
    global MODEL
    MODEL=load_training_forecast_v2()


def restore_current(policy,rows,zones,prev,M,reference):
    f=check_assignment(rows,zones,prev,M,reference)
    strict=PressureGuardedPolicy(GuardConfig(regret_bp=100),policy.pressure,"pressure_queue")
    strict.total_occupied,strict.total_regret=policy.total_occupied,policy.total_regret
    benchmark=strict(rows,zones,prev,M)
    guard=strict.last_audit
    by={r["pid"]:r for r in rows}
    for p in reference.keys()|benchmark.keys():
        if severe(by[p]):
            assert (p in reference)==(p in benchmark)
    loss=(guard["priority_optimum"]-f[1])//100
    policy.total_score_loss+=loss
    policy.total_occupied+=len(reference)
    policy.total_low_admitted+=sum(not severe(by[p]) for p in reference.keys()-prev.keys())
    regret=max(0,f[4]-guard["minimum_mismatch"])
    policy.total_regret+=regret
    policy.last_audit=dict(guard,regret=regret)
    policy.move_counts.update(p for p,b in prev.items() if reference[p]!=b)


def execute(s,ref,name,live=False):
    policy=JointPolicy(name,pressure_for(s,DESIGN),DESIGN,MODEL,WAIT,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]}
    arrivals=[]
    branched=False
    def act(rows,zones,prev,M):
        nonlocal branched
        t=len(arrivals)
        visible_features(rows,s["patients"],DESIGN,admitted,prev,t)
        visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        if branched or live:
            chosen=policy.decide(rows,zones,prev,M,admitted,t,arrivals)
        else:
            same=ref[t]["assignment"]
            restore_current(policy,rows,zones,prev,M,same)
            chosen=policy.select(rows,zones,prev,M,admitted,t,arrivals,same)
            branched=chosen!=same
        admitted.update({p:t for p in chosen.keys()-prev.keys()})
        return chosen
    result=simulate(s,act,s["move_budget"],4)
    assert len(policy.events)==60 and not result["metrics"]["fallback_count"]
    return dict(metrics=metrics(s,result["trace"]),assignments=[v["assignment"] for v in result["trace"]],
                events=[x for x in policy.events if x["options"] or "reference" in x or "expired" in x])


def job(arg):
    sid,s,trace,methods,live=arg
    runs={n:execute(s,trace,n,live) for n in methods}
    return dict(id=sid,seed=s["seed"],layout=s["layout"],level=s["level"],
                base=metrics(s,trace),arms=runs)


def main():
    parser=ArgumentParser()
    parser.add_argument("label")
    parser.add_argument("--methods",nargs="+",choices=RULES,default=list(RULES))
    parser.add_argument("--seeds",type=int,default=24)
    parser.add_argument("--workers",type=int,default=10)
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--levels",nargs="+",default=["surge"])
    args=parser.parse_args()
    start=perf_counter()
    OUT.mkdir(exist_ok=True)
    with (OUT/(args.label+".jsonl")).open("x",encoding="utf-8") as f,ProcessPoolExecutor(max_workers=args.workers,initializer=init) as pool:
        manifest=dict(args=vars(args),sources={n:sha(Path(__file__).with_name(n+".py")) for n in ("joint_window_policy","run_joint_online","run_joint_windows")})
        f.write(json.dumps(manifest)+"\n")
        for stage in ("confirmation","capacity_sensitivity"):
            items=[(sid,s,r[BASE]["trace"],args.methods,args.live) for sid,s,r in archived(stage)
                   if s["level"] in args.levels and s["seed"]%100<=args.seeds]
            data=[]
            for item in pool.map(job,items):
                data.append(item)
                f.write(json.dumps(item,separators=(",",":"))+"\n")
                f.flush()
                if len(data)%8==0:
                    print(stage,len(data),round(perf_counter()-start,1),"s",flush=True)
            for name in [BASE]+args.methods:
                ms=[r["base"] if name==BASE else r["arms"][name]["metrics"] for r in data]
                events=[v for r in data for v in r["arms"].get(name,{}).get("events",[])]
                print(stage,name,sum(r["moves"] for r in ms),
                      [round(mean(r[k] for r in ms if r[k] is not None),6) for k in
                       ("moves_per_100_patient_days","current_high_move_rate","unprotected_move_rate",
                        "current_high_matching_rate","unprotected_matching_rate","ordinary_mean_wait_h","weighted_wait_h_per_applicant")],
                      {k:sum(bool(e.get(k)) for e in events) for k in ("options","incoming","held","recalled","expired")},flush=True)


if __name__=="__main__":
    main()

