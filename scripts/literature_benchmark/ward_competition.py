"""Online temporary-ward choice using projected competition and displacement costs."""
from collections import Counter
from dataclasses import dataclass

import numpy as np
from scipy.optimize import linear_sum_assignment

from clinical_los_policy import visible_los
from evaluation import state_rows, check_assignment
from exact import _assign_beds
from multistage_forecast_v2 import _arrival_law
from multistage_policy import visible_features
from run_joint_online import DESIGN
from ward_recourse import project


@dataclass(frozen=True)
class Rule:
    mode: str
    paths: int = 24
    horizon: int = 12
    repeated: float = 0.
    protect: float = 0.


RULES = {
    "greedy": Rule("greedy"),
    "demand": Rule("demand"),
    "risk": Rule("risk"),
    "peak": Rule("peak", repeated=.35, protect=.25),
}


def release_draws(rows, selected, admitted, tick, knots, horizon, paths, rng):
    """Conditional release tick for each visible patient, stratified per patient."""
    ages = np.array([tick-admitted[p] if p in admitted else 0 for p in selected])
    grid = np.arange(61)
    curves = np.array([np.interp(grid, knots, rows[p]["clinical_cdf"]) for p in selected])
    baseline = curves[np.arange(len(selected)), ages]
    cumulative = curves[np.arange(len(selected))[:, None], ages[:,None]+np.arange(1,horizon+1)]
    denominator = (1.-baseline)[:,None]
    cdf = np.divide(cumulative-baseline[:,None], denominator,
                    out=np.ones_like(cumulative), where=denominator>0)
    shape = (paths,len(selected))
    quantiles = (rng.random(shape).argsort(axis=0)+rng.random(shape))/paths
    return 1+(quantiles[:,:,None]>cdf).sum(axis=2)


def future_slots(rows, plan, admitted, tick, arrivals, caps, knots, forecast, seed, cfg):
    """Simulate demand under priority admission and first available matching.

    Known people have no future inputs. Future requests use historical donors.
    The continuation is approximate: score then arrival priority, newcomers
    first on a released preferred bed, then waiting inpatients by score.
    """
    horizon = min(59-tick,cfg.horizon)
    paths = cfg.paths
    rng = np.random.default_rng((seed*1000003+tick*7919+371123)%2**32)
    wards = sorted(caps)
    ix = {g:i for i,g in enumerate(wards)}
    capacity = np.array([caps[g] for g in wards])
    beds = int(capacity.sum())
    ids = sorted(rows)
    idx = {p:i for i,p in enumerate(ids)}
    num = len(ids)
    active = np.array([p in plan for p in ids])
    matched = np.array([plan.get(p)==rows[p]["zone"] for p in ids])
    order = np.array([r["arrival"] for r in (rows[p] for p in ids)])
    preferences = np.array([ix[rows[p]["zone"]] for p in ids])
    scores = np.array([rows[p]["score"] for p in ids])
    remaining = release_draws(rows,ids,admitted,tick,knots,horizon,paths,rng)
    choices,probs,weights = _arrival_law(beds,forecast.design_mean,tick,sum(arrivals),horizon)
    counts = rng.choice(choices, size=paths,p=probs)
    requests = np.array([rng.multinomial(n,(*weights,max(0.,1-sum(weights))))[:-1] for n in counts])
    maxnew = int(requests.sum(axis=1).max())
    width = num+maxnew
    shape = (paths,width)
    pref = np.zeros(shape,dtype=int)
    pref[:,:num] = preferences
    due = np.full(shape,1000,dtype=int)
    due[:,:num] = np.where(active,remaining,1000)
    duration = np.ones(shape,dtype=int)
    duration[:,:num] = remaining
    enter = np.full(shape,1000,dtype=int)
    enter[:,:num] = order-tick
    grade = np.zeros(shape,dtype=int)
    grade[:,:num] = scores
    for w in range(paths):
        n = int(requests[w].sum())
        if not n:
            continue
        donors = rng.integers(len(forecast._durations),size=n)
        part = slice(num,num+n)
        pref[w,part] = [ix[forecast._zones[d]] for d in donors]
        grade[w,part] = [forecast._scores[d][0] for d in donors]
        duration[w,part] = [forecast._durations[d] for d in donors]
        enter[w,part] = np.repeat(np.arange(1,horizon+1),requests[w])
    here = np.zeros(shape,dtype=bool)
    here[:,:num] = active
    correct = np.zeros(shape,dtype=bool)
    correct[:,:num] = matched
    waiting = ~here
    rank = grade*256-enter+rng.random(shape)
    priority = np.argsort(-rank,axis=1)
    world = np.arange(paths)[:,None]
    free = np.empty((paths,horizon,len(wards)),dtype=int)
    temporary = np.zeros((paths,horizon,num),dtype=bool)
    for h in range(1,horizon+1):
        here &= due>h
        correct &= here
        slots = beds-here.sum(axis=1)
        available = waiting & (enter<=h)
        taken = available[world,priority]
        take = taken & (np.cumsum(taken,axis=1)<=slots[:,None])
        incoming = np.zeros_like(here)
        incoming[world,priority] = take
        waiting &= ~incoming
        here |= incoming
        due[incoming] = h+duration[incoming]
        for g,c in enumerate(capacity):
            wants = (pref==g) & here
            open_beds = c-(wants & correct).sum(axis=1)
            for candidates in (wants & incoming, wants & ~incoming & ~correct):
                ordered = candidates[world,priority]
                picked = ordered & (np.cumsum(ordered,axis=1)<=open_beds[:,None])
                correct[world,priority] |= picked
                open_beds -= picked.sum(axis=1)
            free[:,h-1,g] = open_beds
        temporary[:,h-1,:] = (here & ~correct)[:,:num]
    return {g:free[:,:,j] for g,j in ix.items()}, {p:temporary[:,:,idx[p]] for p in plan if plan[p]!=rows[p]["zone"]}


def minimum_flow(wrong, vacancies, old, target, pref, cost):
    """One column per available temporary place. Minimize moves before risk."""
    seats = [g for g in sorted(vacancies) for _ in range(vacancies[g])]
    n = len(wrong)
    if n==0:
        return {}
    # One lateral move outweighs every possible secondary-cost change.
    width = 1+2*n*(1+max((abs(v) for v in cost.values()),default=0))
    weights = np.asarray([[np.inf if pref[p]==g else
                           width*int(p in old and old[p]!=g)+cost.get((p,g),0.)
                           +1e-7*int(g!=target[p]) for g in seats] for p in wrong])
    people,positions = linear_sum_assignment(weights)
    assert len(people)==n
    return {wrong[i]:seats[j] for i,j in zip(people,positions)}


def potential(assignment, pref, active, free):
    """Upper envelope of projected temporary overloads, counted once per origin."""
    components = {}
    for g in free:
        occupancy = sum((active[p].astype(int) for p in active if assignment[p]==g),np.zeros_like(free[g]))
        components[g] = occupancy-free[g]
    return components


def improve_peak(choice, old, pref, active, free, vacancies, costs):
    """Descent on the joint peak plus repeat exposure with equal immediate moves."""
    def excess(diff):
        return np.maximum(0,diff.max(axis=1)).mean()
    change = dict(choice)
    peaks = potential(choice,pref,active,free)
    values = {g:excess(v) for g,v in peaks.items()}
    for _ in range(6):
        best = None
        gain = 1e-9
        slack = vacancies-Counter(change.values())
        for p,g in change.items():
            options = [(None,f) for f in slack if f!=g]
            options.extend((q,f) for q,f in change.items() if p<q and g!=f and pref[q]!=g)
            for q,f in options:
                if pref[p]==f:
                    continue
                if int(old.get(p)==g)+int(old.get(q)==f)!=int(old.get(p)==f)+int(old.get(q)==g):
                    continue
                shift = active[p].astype(int)
                benefit = costs[p,g]-costs[p,f]
                if q is not None:
                    shift -= active[q]
                    benefit += costs[q,f]-costs[q,g]
                reduction = values[g]+values[f]-excess(peaks[g]-shift)-excess(peaks[f]+shift)+.15*benefit
                if reduction>gain:
                    gain,best = reduction,(p,q,g,f,shift)
        if best is None:
            break
        p,q,g,f,shift = best
        change[p] = f
        if q is not None:
            change[q] = g
        peaks[g] -= shift
        peaks[f] += shift
        for ward in (g,f):
            values[ward] = excess(peaks[ward])
    return change


def decide(rows,zones,prev,prior,reference,admitted,tick,arrivals,knots,forecast,seed,cfg,history,cache):
    caps = Counter(zones.values())
    by = {r["pid"]:r for r in rows}
    pref = {p:r["zone"] for p,r in by.items()}
    old = {p:zones[b] for p,b in prev.items()}
    target = {p:zones[b] for p,b in reference.items()}
    before = {p:zones[prior[p]] for p in prev}
    anchor = project(old,before,target,pref,caps)
    fixed = {p:g for p,g in target.items() if pref[p]==g}
    wrong = sorted(target.keys()-fixed.keys())
    vacancies = caps-Counter(fixed.values())
    last = Counter(old[p] for p in wrong if p in old)
    displaced = last-vacancies
    new = [p for p in wrong if p not in old]
    several = (bool(displaced) or (new and len(vacancies-last)>1))
    if cfg.mode=="greedy" or not several or tick==59:
        return _assign_beds(anchor,zones,prev),None
    key = tick,cfg.paths,cfg.horizon
    if key not in cache:
        cache[key] = future_slots(by,target,admitted,tick,arrivals,caps,knots,forecast,seed,cfg)
    free,active = cache[key]
    available = {g for g in vacancies if vacancies[g]>0}
    pressure = {}
    for g in available:
        # A bed is contested when the temporary capacity shrinks below
        # the current number reserved for existing occupants plus a potential arrival.
        number = min(vacancies[g],last[g]+int(last[g]<vacancies[g]))
        pressure[g] = np.maximum(0,number-free[g])/max(1,number)
    costs = {}
    for p in wrong:
        weight = 1+cfg.repeated*int(history[p]>0)+cfg.protect*int(max(by[p]["score"],by[p]["initial_score"])>=4)
        for g in sorted(available):
            if pref[p]==g:
                continue
            risk = pressure[g] if cfg.mode=="demand" else pressure[g]*active[p]
            costs[p,g] = weight*risk.max(axis=1).mean()
    chosen = minimum_flow(wrong,vacancies,old,target,pref,costs)
    if cfg.mode=="peak":
        chosen = improve_peak(chosen,old,pref,active,free,vacancies,costs)
    assert sum(chosen[p]!=old[p] for p in wrong if p in old)==sum(anchor[p]!=old[p] for p in wrong if p in old)
    result = _assign_beds({**fixed,**chosen},zones,prev)
    return result,dict(t=tick,changed=any(chosen[p]!=anchor[p] for p in wrong),
                       loss=sum(costs[p,chosen[p]] for p in wrong),
                       anchor_loss=sum(costs[p,anchor[p]] for p in wrong))


def rollout(s,plans,name,forecast,cache):
    from ward_return_policy import OPTIONS,decide_return
    prev = s["initial"]
    prior = s["initial"]
    admitted = {p:0 for p in prev}
    history = Counter()
    arrivals = []
    results = []
    events = []
    zones = s["zones"]
    for tick,reference in enumerate(plans):
        # A discharge is observed at the current decision, before any allocation.
        prev = {p:b for p,b in prev.items() if admitted[p]+s["patients"][p]["service_steps"]>tick}
        assert prev.keys()=={p for p in prior if p in reference}
        rows = state_rows(s,tick,prev,admitted)
        visible_features(rows,s["patients"],DESIGN,admitted,prev,tick)
        visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==tick and r["pid"] not in prev for r in rows))
        if name in OPTIONS:
            assignment,event = decide_return(rows,zones,prev,reference,admitted,tick,arrivals,
                                    s["los_knots"],forecast,s["seed"],OPTIONS[name],history,cache,s["move_budget"])
        else:
            assignment,event = decide(rows,zones,prev,prior,reference,admitted,tick,arrivals,
                                      s["los_knots"],forecast,s["seed"],RULES[name],history,cache)
        moves = sum(assignment[p]!=b for p,b in prev.items())
        if moves>s["move_budget"]:
            raise RuntimeError((s["seed"],len(zones),name,tick,moves,s["move_budget"]))
        check_assignment(rows,zones,prev,s["move_budget"],assignment)
        assert assignment.keys()==reference.keys()
        if name not in OPTIONS:
            assert all((zones[b]==s["patients"][p]["zone"])==(zones[reference[p]]==s["patients"][p]["zone"])
                       for p,b in assignment.items())
        if event is not None:
            events.append(event)
        history.update(p for p,b in prev.items() if b!=assignment[p])
        admitted.update({p:tick for p in assignment.keys()-prev.keys()})
        results.append(assignment)
        prev,prior = assignment,reference
    return dict(assignments=results,events=events)

