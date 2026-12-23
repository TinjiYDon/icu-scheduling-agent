"""Re-solve with minimum personal time burdens and certify the historical safeguards."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from time import perf_counter

from evaluation import state_rows, score_at
from joint_window_model import solve, ARMS
from multistage_policy import visible_features
from multistage_policy_v2 import severe
from pressure_exact import PressureGuardedPolicy
from recourse_archive import sha
from run_joint_online import DESIGN
from run_joint_windows import jobs, OUT, audit, materialize, metrics
from run_stability_benchmark import pressure_for
from stability_model import GuardConfig


def verify_episode(s,ref,plans,offline):
    trace=materialize(s,plans)
    previous=s["initial"]
    admitted={p:0 for p in previous}
    pressure=pressure_for(s,DESIGN)
    loss=occupied=regret=low=0
    locks=[]
    tally=Counter()
    for t,(row,base) in enumerate(zip(trace,ref,strict=True)):
        x=row["assignment"]
        prev={p:b for p,b in previous.items() if p in x}
        rows=state_rows(s,t,prev,admitted)
        visible_features(rows,s["patients"],DESIGN,admitted,prev,t)
        by={r["pid"]:r for r in rows}
        policy=PressureGuardedPolicy(GuardConfig(regret_bp=100),pressure,"pressure_queue")
        policy.total_occupied,policy.total_regret=occupied,regret
        strict=policy(rows,s["zones"],prev,s["move_budget"])
        v=policy.last_audit
        new=set(row["new"])
        severe_actual={p for p in new if severe(by[p])}
        severe_strict={p for p in strict.keys()-prev.keys() if severe(by[p])}
        tally["tie_difference"]+=int(severe_actual!=severe_strict)
        if offline:
            assert severe_actual=={p for p in base["new"] if max(s["patients"][p]["scores"][0],score_at(s["patients"][p],t))>=4}
        else:
            assert severe_actual==severe_strict
        lowest=min((by[p]["score"] for p in new),default=13)
        assert all(by[p]["score"]<=lowest or by[p]["wait_steps"]<6 or severe(by[p]) for p in by.keys()-x.keys())
        delta=v["priority_optimum"]-row["f"][1]
        assert delta in (0,100)
        if delta:
            assert all(by[p]["score"]<4 for p in by.keys()-x.keys())
        loss+=delta//100
        low+=len(new-severe_actual)
        assert loss<=low//4
        d=row["f"][4]
        occupied+=len(x)
        regret+=max(0,d-v["minimum_mismatch"])
        assert regret<=occupied//100 and d<=v["minimum_mismatch"]+v["allowance"]
        if d>v["locked_mismatch"]:
            locks.append(t)
        admitted.update({p:t for p in new})
        previous=x
    tally["raw_loss"]=loss
    return locks,dict(tally)


def task(arg):
    sid,s,trace,prior=arg
    results={}
    for name,cfg in ARMS.items():
        locks=set()
        while True:
            answer=solve(s,trace,cfg,seconds=35,fair=True,lock_times=sorted(locks))
            assert answer["cost"]==answer["cost_bound"]
            violated,counts=verify_episode(s,trace,answer["assignments"],True)
            if not violated:
                break
            assert set(violated)-locks
            locks.update(violated)
        result=audit(s,trace,answer,cfg)
        assert not result["audit"]["priority_queue_excess"] and not result["audit"]["regret_excess"]
        if name=="fixed":
            assert answer["moves"]>=prior
        results[name]=dict(**answer,**result,priority=counts)
    for subset,superset in [("fixed","timing"),("timing","return"),("return","joint"),
                            ("return","first_only"),("joint","joint_first"),("first_only","joint_first")]:
        assert results[superset]["moves"]<=results[subset]["moves"]
    return dict(id=sid,seed=s["seed"],layout=s["layout"],base=metrics(s,trace),arms=results)


if __name__=="__main__":
    p=ArgumentParser()
    p.add_argument("label")
    p.add_argument("--seeds",type=int,default=24)
    args=p.parse_args()
    start=perf_counter()
    with (OUT/(args.label+".jsonl")).open("x",encoding="utf-8") as f,ProcessPoolExecutor(max_workers=10) as pool:
        f.write(json.dumps({n:sha(Path(__file__).with_name(n+".py")) for n in
                 ("joint_certify","joint_window_model","run_joint_windows")})+"\n")
        data=[]
        for x in pool.map(task,jobs(args.seeds)):
            f.write(json.dumps(x,separators=(",",":"))+"\n")
            f.flush()
            data.append(x)
            if len(data)%8==0:
                print(len(data),round(perf_counter()-start,1),flush=True)
    for group in ("equal","proportional"):
        for n in ARMS:
            rows=[r["arms"][n] for r in data if r["layout"]==group]
            print(group,n,[sum(x[k] for x in rows) for k in ("moves","extra")],
                  sum(len(x["exchanges"]) for x in rows),sum(len(x["locks"]) for x in rows),
                  sum(x["priority"]["tie_difference"] for x in rows),flush=True)

