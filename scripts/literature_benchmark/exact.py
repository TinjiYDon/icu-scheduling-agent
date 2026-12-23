"""Original and proposed exact solvers for the common ICU research problem."""
from __future__ import annotations

from collections import Counter
from itertools import combinations, product
from pathlib import Path
import sys
from time import perf_counter

from ortools.sat.python import cp_model

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "case_study"))
from research_model import _assign_beds, _build, _check_input, _key, _solve, evaluate, validate


def _solution(rows, zones, previous, M, assignment):
    answer = dict(assignment=assignment, waiting=sorted({r["pid"] for r in rows} - set(assignment)),
                  f=evaluate(rows, zones, assignment, previous), status="OPTIMAL")
    validate(rows, zones, answer, previous, M)
    return answer


def _front_result(candidates, start, calls=None):
    unique = {}
    for s in candidates:
        unique.setdefault(_key(s), s)
    front = [unique[k] for k in sorted(unique) if not any(
        q != k and all(a <= b for a,b in zip(q,k)) for q in unique)]
    if not front:
        raise RuntimeError("No feasible front")
    return dict(front=front, selected=min(front,key=_key), complete=True,
                runtime_seconds=perf_counter()-start, subproblems=calls)


def jump_front(rows, zones, previous=None, max_moves=0, time_limit=None):
    """Skip redundant epsilon cells using optimal actual mismatch, with proof guard.

    `time_limit` is a cooperative outer budget. Each CP-SAT stage has its own
    original limit; explicitly report budget overruns in the benchmark.
    """
    start=perf_counter()
    previous=dict(previous or {})
    rows=sorted(rows,key=lambda r: r.get("rank",r["pid"]))
    _check_input(rows,zones,previous,max_moves)
    candidates=[]
    calls=0
    for e5 in range(min(max_moves,len(previous))+1):
        upper=len(zones)
        while upper>=0:
            if time_limit is not None and candidates and perf_counter()-start>=time_limit:
                answer=_front_result(candidates,start,calls)
                answer["complete"]=False
                return answer
            sol=_solve(rows,zones,previous,max_moves,epsilon=(upper,e5))
            calls+=1
            if sol["status"]=="INFEASIBLE":
                break
            if sol["status"]!="OPTIMAL":
                if not candidates:
                    raise RuntimeError(f"First jump bound not solved: {sol['status']}")
                partial=_front_result(candidates,start,calls)
                partial["complete"]=False
                return partial
            candidates.append(sol)
            upper=sol["f"][4]-1
    return _front_result(candidates,start,calls)


def sorted_front(rows, zones, previous=None, max_moves=0):
    """Exact rank-prefix front, plus enumeration of at most M incumbent zone changes.

    Valid for the original model: interchangeable beds within each zone, all
    patient-bed pairs feasible, raw score sum and unweighted mismatch count.
    """
    start=perf_counter()
    previous=dict(previous or {})
    _check_input(rows,zones,previous,max_moves)
    zone_names=sorted(set(zones.values()))
    by_id={r["pid"]:r for r in rows}
    old_zone={p:zones[b] for p,b in previous.items()}
    capacity=Counter(zones.values())
    waiting=[r for r in rows if r["pid"] not in previous]
    k=min(len(waiting),len(zones)-len(previous))
    states={}
    for m in range(min(max_moves,len(previous))+1):
        for movers in combinations(sorted(previous),m):
            choices=[tuple(g for g in zone_names if g!=old_zone[p]) for p in movers]
            for destinations in product(*choices):
                old=old_zone.copy()
                old.update(zip(movers,destinations))
                counts=Counter(old.values())
                rem=tuple(capacity[g]-counts[g] for g in zone_names)
                if any(c<0 for c in rem):
                    continue
                mismatch=sum(g!=by_id[p]["zone"] for p,g in old.items())
                state=(rem,m)
                if state not in states or mismatch<states[state][0]:
                    states[state]=(mismatch,old)
    candidates=[]
    rank=lambda x:(-x["W"],x.get("rank",x["pid"]))
    groups={g:sorted((r for r in waiting if r["zone"]==g),key=rank)
            for g in set(r["zone"] for r in waiting)}
    for (rem,m),(old_mismatch,old) in states.items():
        c=dict(zip(zone_names,rem))
        a,b=[],[]
        for g,group in sorted(groups.items()):
            a.extend(group[:c.get(g,0)])
            b.extend(group[c.get(g,0):])
        a.sort(key=rank)
        b.sort(key=rank)
        pool=[(r,0) for r in a]+[(r,1) for r in b]
        pool.sort(key=lambda item:(-item[0]["W"],item[1],item[0].get("rank",item[0]["pid"])))
        r0=sum(tag==0 for _,tag in pool[:k])
        for r in range(r0,min(k,len(a))+1):
            selected=old.copy()
            available=c.copy()
            for patient in a[:r]:
                g=patient["zone"]
                selected[patient["pid"]]=g
                available[g]-=1
            for patient in b[:k-r]:
                g=next(g for g in zone_names if available[g]>0)
                if g==patient["zone"]:
                    raise AssertionError("Prefix selection did not saturate the overflow patient's preferred zone")
                selected[patient["pid"]]=g
                available[g]-=1
            answer=_solution(rows,zones,previous,max_moves,_assign_beds(selected,zones,previous))
            if answer["f"][4]!=old_mismatch+k-r or answer["f"][5]!=m:
                raise AssertionError("Sorting-front objective does not agree with actual-bed solution")
            candidates.append(answer)
    result=_front_result(candidates,start)
    result["capacity_states"]=len(states)
    result["evaluated_representatives"]=len(candidates)
    return result


def lex_policy(rows,zones,previous,max_moves):
    """The current decision rule without the unnecessary full front per step."""
    solution=_solve(sorted(rows,key=lambda r:r["rank"]),zones,previous,max_moves)
    if solution["status"]!="OPTIMAL":
        raise RuntimeError(f"Lexicographic baseline unresolved: {solution['status']}")
    return solution["assignment"]


def improved_policy(rows,zones,previous,max_moves,*,beta=0,delta_per_bed=0,duration=False,
                    movement_cost=0,matching_scale=1,prefer_short_stay=False):
    """ICU model candidates: bounded queue aging and/or estimated mismatch exposure.

    beta is in integer priority units (1000 = one displayed weight unit), the
    age factor reaches 1 after 12 two-hour steps. delta_per_bed bounds raw
    score loss in integer priority units for each newly available bed.
    """
    rows=sorted(rows,key=lambda r:r["rank"])
    model,y,(raw,mismatch,moves)=_build(rows,zones,previous,max_moves)
    zone_names=sorted(set(zones.values()))
    new=[r for r in rows if r["pid"] not in previous]
    k=min(len(new),len(zones)-len(previous))
    best=sum(sorted((r["W"] for r in new),reverse=True)[:k])+sum(r["W"] for r in rows if r["pid"] in previous)
    model.add(raw>=best-delta_per_bed*k)
    age=sum((r["W"]+beta*min(r["wait_steps"],12)//12)*y[r["pid"],g]
            for r in new for g in zone_names)
    exposure=sum(r["remaining_est_steps"]*y[r["pid"],g]
                 for r in rows for g in zone_names if g!=r["zone"])
    solver=cp_model.CpSolver()
    solver.parameters.num_search_workers=1
    solver.parameters.random_seed=0
    solver.parameters.max_time_in_seconds=10
    stages=[(age,True)]
    if prefer_short_stay:
        # At the same protected priority, select lower estimated demand for
        # beds first. The shared forecast is available before admission.
        new_los=sum(r["estimated_los_steps"]*y[r["pid"],g] for r in new for g in zone_names)
        stages.append((new_los,False))
    matching_cost=exposure if duration else mismatch
    if movement_cost:
        # A move is accepted only if the matching benefit pays its cost.
        # Break equal utility in favor of fewer actual moves.
        stages.extend([(matching_scale*matching_cost+movement_cost*moves,False),(moves,False)])
    if duration:
        stages.append((exposure,False))
    stages.extend([(mismatch,False),(moves,False),(raw,True)])
    for objective,maximize in stages:
        if maximize:
            model.maximize(objective)
        else:
            model.minimize(objective)
        status=solver.solve(model)
        if status!=cp_model.OPTIMAL:
            raise RuntimeError(f"Improved model unresolved: {solver.status_name(status)}")
        model.add(objective==solver.value(objective))
    assignment=_assign_beds({p:g for (p,g),v in y.items() if solver.value(v)},zones,previous)
    result=_solution(rows,zones,previous,max_moves,assignment)
    if result["f"][1]<best-delta_per_bed*k:
        raise AssertionError("Raw priority protection failed")
    return assignment
