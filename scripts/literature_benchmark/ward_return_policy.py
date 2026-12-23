"""Second development round: allocate the preferred places and the temporary places jointly."""
from collections import Counter
from dataclasses import dataclass

import numpy as np
from scipy.optimize import linear_sum_assignment
from ortools.sat.python import cp_model

from exact import _assign_beds
from evaluation import check_assignment
from ward_competition import Rule, future_slots
from clinical_los_policy import conditional_release


@dataclass(frozen=True)
class ReturnRule(Rule):
    alignment: float = .0
    residence: float = .0
    early_release: float = .0
    keep_status: bool = False


OPTIONS = {
    "quota": ReturnRule("quota"),
    "joint": ReturnRule("joint",repeated=.3,protect=.2,alignment=.025,residence=.25),
    "guarded": ReturnRule("joint",repeated=.2,protect=.3,alignment=.15,residence=.4),
    "turnover": ReturnRule("joint",repeated=.2,protect=.25,alignment=.02,residence=.6,early_release=.5),
    "marginal": ReturnRule("marginal",repeated=.10,protect=.10,alignment=.08,keep_status=True),
    "marginal_free": ReturnRule("marginal",repeated=.10,protect=.10,alignment=.08,residence=.15),
    "reserve": ReturnRule("marginal",repeated=.10,protect=.10,alignment=.20,keep_status=True),
    "capacity_only": ReturnRule("capacity",alignment=.08,keep_status=True),
    "guarded_status": ReturnRule("joint",repeated=.2,protect=.3,alignment=.15,residence=.4,keep_status=True),
    "no_shortage": ReturnRule("no_shortage",repeated=.2,protect=.3,alignment=.15,residence=.4,keep_status=True),
    "no_survival": ReturnRule("no_survival",repeated=.2,protect=.3,alignment=.15,keep_status=True),
}


def label(row):
    return 2 if row["score"]>=4 else int(row["initial_score"]>=4)


def assignment_cost(wrong, prev_ward, target, pref, by, free, survival, vacancies, history, cfg, active):
    """Price future shortage while still exposed, repeated transfer and mismatch duration."""
    n = Counter(prev_ward[p] for p in wrong if p in prev_ward)
    loss = {}
    load = {g:sum((active[p].astype(int) for p in active if target[p]==g),np.zeros_like(free[g]))
            for g in vacancies}
    for p in wrong:
        row = by[p]
        for g in vacancies:
            if cfg.mode=="quota":
                loss[p,g] = int(target[p]!=g)
                continue
            moving = p in prev_ward and prev_ward[p]!=g
            burden = cfg.repeated*int(history[p]>0)+cfg.protect*int(label(row)>0)
            cost = cfg.alignment*(target[p]!=g)+burden*moving
            if g!=pref[p]:
                use = min(vacancies[g],max(1,n[g]+int(p not in prev_ward or prev_ward[p]!=g)))
                projected = np.maximum(0,use-free[g])/max(1,use)
                future = survival[p]
                # Probability of still needing the bed at the first and subsequent shortages.
                if cfg.mode=="no_shortage":
                    risk = 0.
                elif cfg.mode=="no_survival":
                    risk = projected.max(axis=1).mean()
                elif cfg.mode in ("marginal","capacity"):
                    others = load[g]
                    if target[p]==g and p in active:
                        others = others-active[p]
                    tight = others>=free[g]
                    if cfg.mode=="capacity":
                        risk = tight.any(axis=1).mean()
                    else:
                        risk = (tight*active.get(p,future)).max(axis=1).mean()
                else:
                    risk = (projected*future).max(axis=1).mean()
                cost += risk*(1+burden)+cfg.residence*future.mean()
                cost -= cfg.early_release*(1-future[min(2,len(future)-1)])*(p in prev_ward)
            loss[p,g] = cost
    return loss


def limit_moves(cost, changed, allowed, limit):
    """Exact integer solution if the unconstrained assignment requires too many transfers."""
    model = cp_model.CpModel()
    edges = {(i,j):model.new_bool_var("") for i,j in zip(*np.nonzero(allowed))}
    for i in range(cost.shape[0]):
        model.add_exactly_one(v for (a,b),v in edges.items() if i==a)
    for j in range(cost.shape[1]):
        model.add_at_most_one(v for (a,b),v in edges.items() if j==b)
    model.add(sum(v for edge,v in edges.items() if changed[edge])<=limit)
    model.minimize(sum(round(10000*cost[e])*x for e,x in edges.items()))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    status = solver.solve(model)
    if status==cp_model.INFEASIBLE:
        return None
    assert status==cp_model.OPTIMAL
    return sorted((i,j) for (i,j),x in edges.items() if solver.value(x))


def allocate(people, free, goals, by, pref, old, opportunity, limit, target, cfg, relaxed=False):
    # Each preferred place carries its reference severity class, allowing a
    # replacement within that class. Generic places are for temporary care.
    columns = []
    for g in sorted(free):
        labels = sorted(goals[g],reverse=True)[:free[g]]
        columns.extend((g,q) for q in labels)
        columns.extend((g,None) for _ in range(free[g]-len(labels)))
    rows = len(people)
    matrix = np.full((len(columns),len(columns)),np.inf)
    changes = np.zeros_like(matrix,dtype=bool)
    size = max(1,rows)
    move_weight = 1+(1+2*max(map(abs,opportunity.values()),default=0))*size
    group_weight = move_weight*(size+1)
    match_weight = group_weight*(2*size+1)
    for j,(g,group) in enumerate(columns):
        if group is None or relaxed:
            matrix[rows:,j] = 0 if group is None else match_weight
        for i,p in enumerate(people):
            correct = pref[p]==g
            if not relaxed and correct!=(group is not None):
                continue
            if not relaxed and (cfg.keep_status or (cfg.mode=="marginal" and label(by[p])>0)):
                if correct!=(target[p]==pref[p]):
                    continue
            changes[i,j] = p in old and old[p]!=g
            cost = opportunity[p,g]+move_weight*int(changes[i,j])
            if group is not None:
                if not correct:
                    cost += match_weight
                else:
                    cost += group_weight*abs(label(by[p])-group)
            matrix[i,j] = cost
    try:
        ri,rj = linear_sum_assignment(matrix)
    except ValueError:
        return None
    pairs = list(zip(ri,rj))
    if changes[ri,rj].sum()>limit:
        pairs = limit_moves(matrix,changes,np.isfinite(matrix),limit)
        if pairs is None:
            return None
    return {people[i]:columns[j][0] for i,j in pairs if i<rows}


def decide_return(rows,zones,prev,reference,admitted,tick,arrivals,knots,forecast,seed,cfg,history,cache,limit):
    by = {r["pid"]:r for r in rows}
    target = {p:zones[b] for p,b in reference.items()}
    old = {p:zones[b] for p,b in prev.items()}
    pref = {p:by[p]["zone"] for p in target}
    locked = {p:g for p,g in old.items() if g==pref[p]}
    if old==target:
        return dict(prev),None
    available = Counter(zones.values())-Counter(locked.values())
    goals = {g:[] for g in set(zones.values())}
    for p,g in target.items():
        if g==pref[p]:
            goals[g].append(label(by[p]))
    for p,g in locked.items():
        bucket = goals[g]
        if bucket:
            bucket.remove(min(bucket,key=lambda q:(abs(q-label(by[p])),q)))
    people = sorted(target.keys()-locked.keys())
    if not people:
        return dict(prev),None
    if tick==59 or cfg.mode=="quota":
        opportunity = {(p,g):int(g!=target[p]) for p in people for g in available}
    else:
        key = tick,cfg.paths,cfg.horizon
        if key not in cache:
            cache[key] = future_slots(by,target,admitted,tick,arrivals,Counter(zones.values()),knots,forecast,seed,cfg)
        free,active = cache[key]
        horizons = np.arange(1,min(cfg.horizon,59-tick)+1)
        survival = {p:1-conditional_release(knots,by[p]["clinical_cdf"],
                       tick-admitted[p] if p in prev else 0,horizons) for p in people}
        vacancies = {g:max(0,available[g]-len(goals[g])) for g in available}
        opportunity = assignment_cost(people,old,target,pref,by,free,survival,vacancies,history,cfg,active)
    picked = allocate(people,available,goals,by,pref,old,opportunity,limit,target,cfg)
    repaired = picked is None
    if repaired:
        picked = allocate(people,available,goals,by,pref,old,opportunity,limit,target,cfg,relaxed=True)
    assert picked is not None
    assignment = _assign_beds({**locked,**picked},zones,prev)
    event = dict(t=tick,changed=any(zones[b]!=target[p] for p,b in assignment.items()),repair=repaired)
    return assignment,event

