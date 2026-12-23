"""Hindsight bounds. Never import this module inside an online policy."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from time import perf_counter

from ortools.sat.python import cp_model
from recourse_archive import BASE, OUT, archived, sha
from exact import _assign_beds
from recoverable_recourse import options


def repair_dp(s, trace):
    """Drop intermediate group and queue gates. State is the set of live deviations."""
    z=s["zones"]
    pref={p:r["zone"] for p,r in s["patients"].items()}
    prev={p:z[b] for p,b in s["initial"].items()}
    layer={():0}
    peak=1
    for step in trace:
        target={p:z[b] for p,b in step["assignment"].items()}
        nxt={}
        for key,cost in layer.items():
            before={p:g for p,g in prev.items() if p in target}
            before.update((p,g) for p,g in key if p in target)
            planned=sum(g!=target[p] for p,g in before.items())
            old=_assign_beds(before,z,{})
            for kept,_ in options(old,target,pref,z,s["move_budget"],[],len(z),step["t"]==len(trace)-1):
                state=tuple((p,before[p]) for p in kept)
                value=cost+planned-len(kept)
                if value<nxt.get(state,float("inf")):
                    nxt[state]=value
        if not nxt:
            raise AssertionError("shadow path disappeared")
        peak=max(peak,len(nxt))
        prev,layer=target,nxt
    return dict(optimum=layer[()],peak_states=peak)


def intervals(s, trace, lock_new=False):
    """Constant assignment segments terminate at each shadow move or discharge."""
    z=s["zones"]
    caps=Counter(z.values())
    pref={p:r["zone"] for p,r in s["patients"].items()}
    model=cp_model.CpModel()
    current={p:{z[b]:1} for p,b in s["initial"].items()}
    previous=s["initial"]
    segments=[]
    costs=[]
    forced=0
    for step in trace:
        t=step["t"]
        a=step["assignment"]
        for p in step["departures"]:
            del current[p]
        for p,b in sorted(a.items()):
            if p in previous and b==previous[p]:
                continue
            target=z[b]
            if p in previous and z[previous[p]]==pref[p]:
                raise AssertionError("matched patient moved")
            if target==pref[p] or (lock_new and p not in previous):
                x={target:1}
                forced+=int(p in previous)
            else:
                x={g:model.new_bool_var("") for g in sorted(caps) if g!=pref[p]}
                model.add_exactly_one(x.values())
                for g,v in x.items():
                    model.add_hint(v,int(g==target))
                if p in previous:
                    move=model.new_bool_var("")
                    for g,v in current[p].items():
                        model.add(move>=v-x.get(g,0))
                    costs.append(move)
                    model.add_hint(move,1)
            current[p]=x
            segments.append((p,t,x))
        for g,n in caps.items():
            model.add(sum(x.get(g,0) for x in current.values())<=n)
        previous=a
    model.minimize(sum(costs))
    solver=cp_model.CpSolver()
    solver.parameters.num_search_workers=1
    solver.parameters.random_seed=0
    solver.parameters.max_time_in_seconds=12
    solver.parameters.linearization_level=2
    status=solver.solve(model)
    if status!=cp_model.OPTIMAL:
        raise AssertionError(f"Uncertified interval solution: {solver.status_name(status)}")
    assignments=[[p,t,next(g for g,v in x.items() if solver.value(v))] for p,t,x in segments]
    return dict(status=solver.status_name(status),lower=forced+round(solver.best_objective_bound),
                optimum=forced+int(solver.objective_value),returns=forced,
                lateral=len(costs),segments=assignments)


def check_intervals(s,trace,solution,lock_new):
    z=s["zones"]
    prev=s["initial"]
    old=prev
    ward={p:z[b] for p,b in prev.items()}
    events={(p,t):g for p,t,g in solution["segments"]}
    moves=0
    for step in trace:
        t,shadow=step["t"],step["assignment"]
        prev={p:b for p,b in prev.items() if p in shadow}
        ward={p:events.get((p,t),ward.get(p)) for p in shadow}
        if Counter(ward.values())-Counter(z.values()):
            raise AssertionError("capacity violation")
        plan=_assign_beds(ward,z,prev)
        for p,b in plan.items():
            pref=s["patients"][p]["zone"]
            if (pref==z[b])!=(pref==z[shadow[p]]):
                raise AssertionError("changed a match status")
            if p in prev and prev[p]!=b:
                if old[p]==shadow[p]:
                    raise AssertionError("unauthorized move")
                moves+=1
            if lock_new and p not in prev and z[b]!=z[shadow[p]]:
                raise AssertionError("changed locked placement")
        prev,old=plan,shadow
    if moves!=solution["optimum"]:
        raise AssertionError("incorrect movement certificate")


def job(arg):
    sid,s,tr=arg
    answer=dict(id=sid,baseline=sum(x["f"][5] for x in tr),repair=repair_dp(s,tr))
    for key,lock in (("lock",True),("free",False)):
        result=intervals(s,tr,lock)
        check_intervals(s,tr,result,lock)
        answer[key]=result
    return answer


def main():
    parser=ArgumentParser()
    parser.add_argument("label")
    parser.add_argument("--seeds",type=int,default=24)
    args=parser.parse_args()
    start=perf_counter()
    OUT.mkdir(exist_ok=True)
    with (OUT/(args.label+".jsonl")).open("x",encoding="utf-8") as f,ProcessPoolExecutor(max_workers=8) as pool:
        f.write(json.dumps(dict(source=sha(Path(__file__)),seeds=args.seeds))+"\n")
        for stage in ("confirmation","capacity_sensitivity"):
            items=[(sid,s,r[BASE]["trace"]) for sid,s,r in archived(stage) if s["level"]=="surge" and s["seed"]%100<=args.seeds]
            totals=Counter()
            for j,x in enumerate(pool.map(job,items),1):
                totals.update(base=x["baseline"],copy=x["repair"]["optimum"],lock=x["lock"]["optimum"],free=x["free"]["optimum"])
                f.write(json.dumps(x,separators=(",",":"))+"\n")
                f.flush()
                if j%8==0 or j==len(items):
                    print(stage,j,totals,round(perf_counter()-start,1),"s",flush=True)


if __name__=="__main__":
    main()

