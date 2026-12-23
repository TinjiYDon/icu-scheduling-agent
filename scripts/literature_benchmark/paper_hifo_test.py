"""Pure enumeration oracle and small reproducible development replay for HIFO."""
import hashlib
import json
import platform
import random
import sys
from collections import Counter
from itertools import combinations, permutations, product
from pathlib import Path
from statistics import mean, median

import ortools
import paper_hifo
import paper_hifo_fixed

OUT = Path(__file__).resolve().parents[3]/"output"/"icu_paper_run"/"hifo"


def example(n, seed):
    rng = random.Random(seed)
    beds = {i: "AB"[i%2] for i in range(n)}
    old = {i:i for i in range(n-1)}
    rows = []
    for i in range(n+1):
        score = 3 if i >= n-1 else 2
        rows.append(dict(pid=i,zone=rng.choice("AB"),arrival=0,score=score,W=1000+100*score))
    paths = []
    for s in range(3):
        people = {r["pid"]:dict(arrival=0,zone=r["zone"],scores=[r["score"]],
                                service_steps=rng.randint(1,3)) for r in rows}
        for t in (1,2):
            for _ in range(s if t == 1 else rng.randrange(3)):
                people[len(people)] = dict(arrival=t,zone="A" if t == 1 else rng.choice("AB"),
                                            scores=[1],service_steps=3)
        paths.append(dict(initial=old,admitted=dict.fromkeys(old,0),patients=people,horizon=3,root_tick=0))
    return rows,beds,old,1,paths,0


def actions(rows,beds,old,M,*_):
    pref = {r["pid"]:r["zone"] for r in rows}
    score = {r["pid"]:r["score"] for r in rows}
    entrants = pref.keys()-old.keys()
    take = min(len(entrants),len(beds)-len(old))
    maximum = sum(sorted((score[i] for i in entrants),reverse=True)[:take])
    for chosen in combinations(sorted(entrants),take):
        if sum(score[i] for i in chosen) != maximum:
            continue
        for order in permutations(beds,len(old)+take):
            assignment = dict(zip((*old,*chosen),order))
            R = sum(assignment[i] != b for i,b in old.items())
            D = sum(pref[i] != beds[b] for i,b in assignment.items())
            if R <= M:
                yield assignment,D,R


def flow_options(demand, cap, adaptive):
    # Enumerate all integer response tuples and check collinearity directly.
    for x in product(range(cap+1),repeat=len(demand)):
        if not adaptive and len(set(x)) != 1:
            continue
        if any(x[i]!=x[j] and demand[i]==demand[j] for i,j in combinations(range(len(x)),2)):
            continue
        if all((x[j]-x[i])*(demand[k]-demand[i]) == (x[k]-x[i])*(demand[j]-demand[i])
               for i,j,k in combinations(range(len(x)),3)):
            yield x


def oracle(case, adaptive, price, reserve, ref=None):
    rows,beds,old,M,paths,tick = case
    H = paths[0]["horizon"]-1 if paths else 0
    caps = Counter(beds.values())
    arr = [Counter((r["arrival"],r["zone"]) for r in w["patients"].values()
                   if r["arrival"]>0) for w in paths]
    keys = [(t,g) for t in range(1,H+1) for g in caps]
    options = [list(flow_options([a[t,g] for a in arr],caps[g],adaptive)) for t,g in keys]
    best = float("inf")
    winners = []
    feasible = 0
    for root,D,R in actions(*case):
        if ref and (root.keys()!=ref[0].keys() or D>ref[1] or R>ref[2]):
            continue
        now = sum(r["W"]/1000 for r in rows if r["pid"] not in root) + D + price*R
        waiting = Counter(r["zone"] for r in rows if r["pid"] not in root)
        for values in product(*options):
            flows = dict(zip(keys,values))
            costs = []
            for s,w in enumerate(paths):
                served = Counter()
                requests = waiting.copy()
                cost = 0
                for h in range(1,H+1):
                    n = Counter(beds[b] for p,b in root.items() if w["patients"][p]["service_steps"]>h)
                    for g in caps:
                        requests[g] += arr[s][h,g]
                        served[g] += flows[h,g][s]
                    left = sum(requests.values())-sum(served.values())
                    if left < 0 or any(n[g]+served[g]>caps[g] for g in caps):
                        break
                    cost += left + sum(max(0,requests[g]-served[g]) for g in caps)
                    if h == H:
                        cost += max(0,reserve-len(beds)+sum(n.values())+sum(served.values()))
                else:
                    costs.append(cost)
                    continue
                break
            if len(costs) != len(paths):
                continue
            feasible += 1
            total = round(now+max(costs,default=0),6)
            if total<best:
                best,winners = total,[]
            if total==best:
                winners.append((root,flows))
    return best,feasible,winners


def check(case, adaptive=True, price=1, reserve=0, ref=None):
    best,count,winners = oracle(case,adaptive,price,reserve,ref)
    variant = paper_hifo_fixed if ref else paper_hifo
    a,s = variant.decide(*case,move_cost=price,reserve=reserve,adaptive=adaptive,audit=True,
                         **({"ref_assignment":ref[0]} if ref else {}))
    assert s["optimal"] and abs(s["objective"]-best)<1e-7 and abs(s["bound"]-best)<1e-7
    assert any(a == root and all(s["flows"][f"{h}/{g}"]==list(v) for (h,g),v in flow.items())
               for root,flow in winners)
    if ref:
        assert s["equal_rd"]
    return dict(beds=len(case[1]),mode=s["mode"],fixed=bool(ref),fee=price,reserve=reserve,
                feasible=count,optima=len(winners),cost=best,root=a,flows=s["flows"],slopes=s["slopes"])


def suite():
    results = []
    for n in (2,3,4):
        for seed in (1,2):
            case = example(n,seed)
            ref = min(actions(*case),key=lambda t:(t[1],t[2]))
            for adaptive in (True,False):
                results.append(check(case,adaptive,.5 if seed==1 else 3,seed-1))
            results.append(check(case,True,1,0,ref))
            before = json.dumps(case,sort_keys=True)
            action,stats = paper_hifo_fixed.decide(*case,ref_assignment=ref[0],time_limit=0)
            assert action == ref[0] and stats["fallback"] and stats["fallback_count"]==1
            assert before == json.dumps(case,sort_keys=True)
    last = list(example(4,3))
    last[4] = []
    results.append(check(last))
    # Low-demand world must not receive any patient. The high-demand world
    # needs a nonconstant rule (one of two requests in a one-bed A ward).
    empty = ([],{1:"A",2:"B"},{},0,[
        dict(initial={},admitted={},patients={i:dict(arrival=1,zone="A") for i in range(j)},
             horizon=3,root_tick=0) for j in (0,2)],0)
    rich = check(empty)
    static = check(empty,False)
    assert rich["cost"] < static["cost"] and rich["slopes"]["1/A"] == [1,2]
    results.extend((rich,static))
    for seed in (3,4,5):
        case = example(2,seed)
        for s,w in enumerate(case[4]):
            w["horizon"] = 4
            if s:
                w["patients"][len(w["patients"])] = dict(arrival=3,zone="A",scores=[2],service_steps=1)
        results.append(check(case,reserve=1))
        results.append(check(case,False))
    # Verify the full common 4/10-path interface, including identical prefixes.
    for size in (4,10):
        case = list(example(2,6))
        case[4] = [case[4][i%3] for i in range(size)]
        root,stats = paper_hifo.decide(*case,audit=True)
        for f in stats["flows"].values():
            assert all(f[i] == f[i%3] for i in range(size))
        assert stats["optimal"] and stats["paths"] == size
    return results


def development():
    import paper_data as d
    import paper_run as run
    run.init()
    cfg = dict(seed=7299001,beds=40,level="surge",layout="equal")
    scenario = d.scene(cfg,d.loadpool("dev"))
    history = run.trajectory("hifo:1,2",scenario)
    metrics = run.validate(scenario,history)
    records = [q["solver_stats"] for q in history["trace"]]
    durations = [s["seconds"] for s in records]
    assert records[-1]["paths"] == records[-1]["horizon"] == 0
    return dict(config=cfg,statuses=metrics["statuses"],fallback=metrics["inner_fallback"],
                mean_seconds=mean(durations),median_seconds=median(durations),
                nonzero=sum(s["active_slopes"] or 0 for s in records),records=records)


if __name__=="__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    hash_of = lambda p:hashlib.sha256(Path(p).read_bytes()).hexdigest()
    summary = dict(python=platform.python_version(),ortools=ortools.__version__,
                   sha256={Path(p).name:hash_of(p) for p in (paper_hifo.__file__,paper_hifo_fixed.__file__,__file__)})
    summary["cases"] = suite()
    print(len(summary["cases"]),"enumerations passed",flush=True)
    if "--dev" in sys.argv:
        summary["dev"] = development()
        print({k:v for k,v in summary["dev"].items() if k!="records"})
    (OUT/("checks_dev.json" if "--dev" in sys.argv else "checks.json")).write_text(
        json.dumps(summary,indent=2,allow_nan=False),encoding="utf8")
