"""Exact terminal C,L,R,D projection; never used for implemented patient decisions."""
from collections import Counter, defaultdict
from ortools.sat.python import cp_model
from certified_policy import lift


def project(rows,zones,prev,ref,cost,ordinary,options,rmax,dmax):
    """Optimize all allowed grade vectors at once with stay and match counts.

    A returned witness supplies one_period metrics only. Exposure H is below
    all projected objectives and cannot affect any of those metrics.
    """
    old = {p:zones[b] for p,b in prev.items()}
    pref = {p:r["zone"] for p,r in rows.items()}
    fixed = {p:g for p,g in old.items() if g==pref[p]}
    free = Counter(zones.values())
    free.subtract(fixed.values())
    group = defaultdict(list)
    for p in prev.keys()-fixed.keys():
        group[pref[p],old[p]].append(p)
    protected = ref.keys()-prev.keys()-ordinary
    K = len(ordinary & ref.keys())
    target = sum(cost[p] for p in ordinary & ref.keys())
    # Include only grades selectable in a feasible vector. Aged membership
    # can change between vectors, so separate the corresponding classes.
    pool = defaultdict(list)
    for p in ordinary:
        s = rows[p]["score"]
        if any(q[s] for _,_,q,_ in options):
            pool[s,pref[p],tuple(j for j,o in enumerate(options) if p in o[3])].append(p)
    model = cp_model.CpModel()
    flags = [model.new_bool_var("") for _ in options]
    model.add_exactly_one(flags)
    loss = sum(f*o[1] for f,o in zip(flags,options))
    selected = {}
    price_terms = []
    offset = min(cost[p] for members in pool.values() for p in members)
    for key,members in pool.items():
        s,g,mandatory = key
        members.sort(key=lambda p:(cost[p],p))
        limit = min(max(q[s] for _,_,q,_ in options),len(members))
        x = selected[key] = model.new_int_var(0,limit,"")
        for j in mandatory:
            model.add(x==len(members)).only_enforce_if(flags[j])
        # Exact epigraph of the convex integer prefix-price function.
        charges = [cost[p]-offset for p in members[:limit]]
        y = model.new_int_var(0,sum(charges),"")
        prefix = 0
        for j,w in enumerate(charges):
            if j==0 or w!=charges[j-1]:
                model.add(y>=prefix+w*(x-j))
            prefix += w
        price_terms.append(y)
    for s in {k[0] for k in pool}:
        model.add(sum(v for k,v in selected.items() if k[0]==s)
                  ==sum(f*o[2][s] for f,o in zip(flags,options)))
    price = sum(price_terms)
    model.add(price<target-K*offset)
    stay = {k:model.new_int_var(0,len(v),"") for k,v in group.items()}
    active = (prev.keys()-fixed.keys()) | protected
    demand = Counter(pref[p] for p in active)
    match = {}
    for g,b in free.items():
        m = match[g] = model.new_int_var(0,b,"")
        model.add(m+sum(v for (a,o),v in stay.items() if o==g)<=b)
        model.add(m+sum(v for (a,o),v in stay.items() if a==g)
                  <=demand[g]+sum(v for k,v in selected.items() if k[1]==g))
    moves = len(prev)-len(fixed)-sum(stay.values())
    mismatch = len(ref)-len(fixed)-sum(match.values())
    model.add(moves<=rmax)
    model.add(mismatch<=dmax)
    obj = ((price*2+loss)*(rmax+1)+moves)*(dmax+1)+mismatch
    model.minimize(obj)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    status = solver.solve(model)
    if status==cp_model.INFEASIBLE:
        return ref
    if status!=cp_model.OPTIMAL:
        return None
    plan = fixed.copy()
    for key,patients in group.items():
        for p in patients[:solver.value(stay[key])]:
            plan[p] = old[p]
            free[old[p]] -= 1
    for key,members in pool.items():
        active.update(members[:solver.value(selected[key])])
    for g,m in match.items():
        patients = sorted(p for p in active-plan.keys() if pref[p]==g)
        for p in patients[:solver.value(m)]:
            plan[p] = g
            free[g] -= 1
    plan.update(zip(sorted(active-plan.keys()),free.elements()))
    actual = (sum(cost[p]-offset for p in plan.keys() & ordinary),
              sum(old[p]!=plan[p] for p in prev),sum(pref[p]!=g for p,g in plan.items()))
    if actual!=tuple(solver.value(x) for x in (price,moves,mismatch)):
        raise AssertionError("Terminal lifting disagreement")
    return lift(plan,zones,prev)

