"""Nested offline optimization and validation against physical assignments."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from analyze_equity_groups import group_metrics, GROUPS
from analyze_first_placement import first_placement_metrics
from evaluation import evaluate_trace, state_rows, check_assignment, score_at
from joint_window_model import ARMS, solve
from pressure_exact import PressureGuardedPolicy
from recourse_archive import archived, BASE, ROOT, OUT as PREVIOUS, sha
from stability_model import GuardConfig

OUT = ROOT / "icu_joint_windows"


def metrics(s,trace):
    full = evaluate_trace(s,trace,s["move_budget"],4)
    combined = {**full,**group_metrics(s,trace),**first_placement_metrics(s,trace)}
    return {k:v for k,v in combined.items() if k in ("moves","moves_per_100_patient_days",
            "admission_rate","matching_rate","weighted_wait_h_per_applicant","ordinary_mean_wait_h",
            "ordinary_weighted_wait_h","ordinary_p90_wait_h","p90_wait_h","high_mean_wait_h",
            "high_6h_rate","admission_matching_rate","high_p90_wait_h","occupied_patient_h")
            or k.endswith(("_move_rate","_matching_rate","_first_match_rate"))}


def materialize(s,plans):
    prev=s["initial"]
    admissions={p:0 for p in prev}
    tr=[]
    for t,a in enumerate(plans):
        due={p for p in prev if admissions[p]+s["patients"][p]["service_steps"]<=t}
        before={p:b for p,b in prev.items() if p not in due}
        rows=state_rows(s,t,before,admissions)
        f=check_assignment(rows,s["zones"],before,s["move_budget"],a)
        new=sorted(a.keys()-before.keys())
        admissions.update({p:t for p in new})
        tr.append(dict(t=t,assignment=a,departures=sorted(due),new=new,f=f,runtime_seconds=0,fallback=None))
        prev=a
    return tr


def records(s,trace):
    z=s["zones"]
    old=s["initial"]
    log={}
    for step in trace:
        t=step["t"]
        for p,b in step["assignment"].items():
            entry=log.setdefault(p,dict(start=t,moves=[],wrong=[],match=[]))
            if p in old and b!=old[p]:
                assert z[old[p]]!=z[b] and z[old[p]]!=s["patients"][p]["zone"]
                entry["moves"].append(t)
            entry["match" if z[b]==s["patients"][p]["zone"] else "wrong"].append(t)
        old=step["assignment"]
    return log


def audit(s,ref,answer,cfg):
    tr=materialize(s,answer["assignments"])
    stats=metrics(s,tr)
    base=metrics(s,ref)
    assert answer["moves"]==stats["moves"]
    assert answer["status"]=="OPTIMAL" and answer["moves"]==answer["bound"]
    assert all(abs(stats[k]-base[k])<1e-9 for k in ("ordinary_mean_wait_h","ordinary_weighted_wait_h",
               "weighted_wait_h_per_applicant","admission_rate","high_mean_wait_h","occupied_patient_h"))
    for g in GROUPS:
        assert stats[g+"_move_rate"]<=base[g+"_move_rate"]+1e-9
        assert stats[g+"_matching_rate"]>=base[g+"_matching_rate"]-1e-9
    old,new=records(s,ref),records(s,tr)
    assert old.keys()==new.keys()
    pts=s["patients"]
    swapped=set()
    for p,q in answer["exchanges"]:
        assert p not in swapped and q not in swapped
        swapped.update((p,q))
        t,u=old[p]["start"],old[q]["start"]
        assert new[p]["start"]==u and new[q]["start"]==t and 0<u-t<=cfg.admission
        assert pts[q]["arrival"]<=t and pts[p]["zone"]!=pts[q]["zone"]
        assert all(score_at(pts[p],h)==score_at(pts[q],h) for h in range(t,u+1))
        assert max(pts[p]["scores"]+pts[q]["scores"])<4
        assert min(pts[q]["service_steps"],pts[p]["service_steps"])+t>=s["horizon"] or pts[p]["service_steps"]==pts[q]["service_steps"]
    detail=Counter()
    for p,x in new.items():
        prior=old[p]
        if p not in swapped:
            assert x["start"]==prior["start"]
        if max(pts[p]["scores"])>=4:
            assert prior["match"]==x["match"]
        if p not in s["initial"]:
            assert not (prior["start"] in prior["match"] and x["start"] not in x["match"])
            detail["first_gain"]+=int(x["start"] in x["match"] and prior["start"] not in prior["match"])
        assert len(x["moves"])<=len(prior["moves"])
        assert all(any(abs(a-b)<=cfg.move for b in prior["moves"]) for a in x["moves"])
        assert len(x["wrong"])<=len(prior["wrong"])+cfg.rematch
        detail["later"]+=int(x["start"]>prior["start"])
        detail["earlier"]+=int(x["start"]<prior["start"])
        detail["extra_wrong"]+=max(0,len(x["wrong"])-len(prior["wrong"]))
        detail["max_added_wrong_h"]=max(detail["max_added_wrong_h"],2*(len(x["wrong"])-len(prior["wrong"])))
        detail["max_added_wait_h"]=max(detail["max_added_wait_h"],2*(x["start"]-prior["start"]))
        detail["new_timing"]+=len(set(x["moves"])-set(prior["moves"]))
    prev=s["initial"]
    admitted={p:0 for p in prev}
    occupied=regret=0
    for t,(step,b) in enumerate(zip(tr,ref,strict=True)):
        a=step["assignment"]
        prev={p:v for p,v in prev.items() if p in a}
        rows=state_rows(s,t,prev,admitted)
        assert len(a)==len(b["assignment"]) and len(step["new"])==len(b["new"])
        assert Counter(score_at(pts[p],t) for p in step["new"])==Counter(score_at(pts[p],t) for p in b["new"])
        assert step["f"][4]<=b["f"][4]
        guard=PressureGuardedPolicy(GuardConfig(regret_bp=100),{},"pressure_queue")
        guard(rows,s["zones"],prev,s["move_budget"])
        dstar=guard.last_audit["minimum_mismatch"]
        occupied+=len(a)
        regret+=max(0,step["f"][4]-dstar)
        detail["priority_queue_excess"]+=int(len(rows)>len(s["zones"]) and step["f"][4]>dstar)
        detail["regret_excess"]+=int(regret>occupied//100)
        admitted.update({p:t for p in step["new"]})
        prev=a
    return dict(metrics=stats,audit=dict(detail))


def task(arg):
    sid,s,ref,prior=arg
    start=metrics(s,ref)
    results={}
    for name,cfg in ARMS.items():
        answer=solve(s,ref,cfg)
        if answer["status"]!="OPTIMAL":
            answer=solve(s,ref,cfg,90)
        result=audit(s,ref,answer,cfg)
        if name=="fixed":
            assert answer["moves"]==prior
        else:
            parent={"timing":"fixed","return":"timing","joint":"return",
                    "first_only":"return","joint_first":"joint"}[name]
            assert answer["moves"]<=results[parent]["moves"]
            if name=="joint_first":
                assert answer["moves"]<=results["first_only"]["moves"]
        results[name]=dict(**answer,**result)
    return dict(id=sid,seed=s["seed"],layout=s["layout"],base=start,arms=results)


def jobs(n):
    with (PREVIOUS/"bounds.jsonl").open() as f:
        next(f)
        past={v["id"]:v["free"]["optimum"] for v in map(json.loads,f)}
    for stage in ("confirmation","capacity_sensitivity"):
        for sid,s,r in archived(stage):
            if s["level"]=="surge" and s["seed"]%100<=n:
                yield sid,s,r[BASE]["trace"],past[sid]


def main():
    p=argparse.ArgumentParser()
    p.add_argument("label")
    p.add_argument("--seeds",type=int,default=24)
    p.add_argument("--workers",type=int,default=10)
    args=p.parse_args()
    OUT.mkdir(exist_ok=True)
    target=OUT/(args.label+".jsonl")
    start=perf_counter()
    with target.open("x",encoding="utf-8") as f, ProcessPoolExecutor(max_workers=args.workers) as pool:
        f.write(json.dumps({n:sha(Path(__file__).with_name(n+".py")) for n in ("joint_window_model","run_joint_windows")})+"\n")
        data=[]
        for item in pool.map(task,jobs(args.seeds)):
            data.append(item)
            f.write(json.dumps(item,separators=(",",":"))+"\n")
            f.flush()
            if len(data)%8==0:
                print(len(data),round(perf_counter()-start,1),"s",flush=True)
    for group in ("equal","proportional"):
        sub=[r for r in data if r["layout"]==group]
        print(group,"reference",sum(row["base"]["moves"] for row in sub))
        for k in ARMS:
            ans=[row["arms"][k] for row in sub]
            audits=sum((Counter(r["audit"]) for r in ans),Counter())
            for key in ("max_added_wrong_h","max_added_wait_h"):
                audits[key]=max(r["audit"].get(key,0) for r in ans)
            print(k,sum(r["moves"] for r in ans),round(mean(r["metrics"]["moves_per_100_patient_days"] for r in ans),5),
                  audits,flush=True)


if __name__=="__main__":
    main()

