"""Exact waiting refinements for a strict roster with at most one score point lost.

This module is deliberately separate from the archived waiting_model.py.
Fallback uses its unchanged CP-SAT model, including its resolution of ties.
"""
from collections import Counter, defaultdict, deque
from math import gcd

from ortools.graph.python import min_cost_flow

from exact import _assign_beds
from waiting_model import _age, _improve as original_improve


def quota_options(rows, ref, ordinary, cutoff, cap, previous, age_guard, charges):
    """Enumerate grade totals. Use the cheapest admissible prefixes as lower bounds."""
    new = ref.keys()-previous.keys()
    fixed_new = new-ordinary
    strict = Counter(rows[p]["score"] for p in new & ordinary)
    pool = defaultdict(list)
    for p in ordinary:
        pool[rows[p]["score"]].append(p)
    for patients in pool.values():
        patients.sort(key=lambda p:(charges[p],p))
    alternatives = [(0,strict)]
    if cap:
        for dropped in (cutoff,cutoff+1):
            if strict[dropped] and len(pool[dropped-1])>strict[dropped-1]:
                changed = strict.copy()
                changed[dropped] -= 1
                changed[dropped-1] += 1
                alternatives.append((1,changed))
    bounds = []
    for loss,counts in alternatives:
        lowest = min([s for s,n in counts.items() if n]+[rows[p]["score"] for p in fixed_new])
        forced = set()
        value = 0
        for s,patients in pool.items():
            required = [p for p in patients if s>lowest and _age(rows[p],age_guard)]
            if len(required)>counts[s]:
                break
            forced.update(required)
            value += sum(charges[p] for p in required)
            need = counts[s]-len(required)
            if need:
                value += sum([charges[p] for p in patients if p not in forced][:need])
        else:
            bounds.append((value,loss,counts,forced))
    return sorted(bounds,key=lambda item:item[:2])


def unique_allocation(network, placement_arcs):
    """Detect nontrivial zero-cost residual cycles containing a placement edge.

    Distances from a zero-length supersource give feasible integral potentials.
    Remove the inverse of the tested arc: a two-step cancellation changes no flow.
    """
    n = network.num_nodes()
    residual = [[] for _ in range(n)]
    for i in range(network.num_arcs()):
        u,v = network.tail(i),network.head(i)
        amount,cost = network.flow(i),network.unit_cost(i)
        if amount<network.capacity(i):
            residual[u].append((v,cost,i))
        if amount:
            residual[v].append((u,-cost,i))
    dist = [0]*n
    todo = deque(range(n))
    active = set(range(n))
    while todo:
        u = todo.popleft()
        active.remove(u)
        for v,cost,i in residual[u]:
            if dist[v]>dist[u]+cost:
                dist[v] = dist[u]+cost
                if v not in active:
                    active.add(v)
                    todo.append(v)
    zero = [[(v,i) for v,c,i in outgoing if dist[v]==dist[u]+c]
            for u,outgoing in enumerate(residual)]
    for u,edges in enumerate(zero):
        for v,edge in edges:
            if edge not in placement_arcs:
                continue
            seen = {v}
            stack = [v]
            while stack:
                for w,i in zero[stack.pop()]:
                    if i==edge or w in seen:
                        continue
                    if w==u:
                        return False
                    seen.add(w)
                    stack.append(w)
    return True


def grouped_problem(rows,zones,prev,ref,charges,ordinary,cutoff,cap,age_guard,forecast,rmax):
    """Same classes and lifting order as the original integer program."""
    forced = ref.keys()-prev.keys()-ordinary
    forced.update(p for p in ordinary if rows[p]["score"]>cutoff+cap)
    optional = {p for p in ordinary-forced if rows[p]["score"]>=cutoff-cap}
    by_class = defaultdict(list)
    fixed = {}
    free = Counter(zones.values())
    for p in prev.keys() | forced | optional:
        r = rows[p]
        old = zones[prev[p]] if p in prev else None
        if old is not None and (rmax==0 or old==r["zone"]):
            fixed[p] = old
            free[old] -= 1
            continue
        kind = 0 if old is not None else 1 if p in forced else 2
        dur = max(1,r["remaining_est_steps"]) if forecast else 0
        key = (kind,old,r["zone"],dur,r["score"] if kind==2 else -1,kind==2 and _age(r,age_guard))
        by_class[key].append(p)
    groups = [(k,sorted(v,key=lambda p:(charges.get(p,0),p))) for k,v in sorted(by_class.items())]
    return fixed,free,groups


def pattern_flow(problem,counts,aged,charges,pressure,ref,prev,rows,ordinary,order):
    """Relax R,D ceilings on a single grade pattern, in the requested objective order."""
    fixed,free,groups = problem
    labels = [g for g in sorted(free) if free[g]]
    sink = len(groups)
    destinations = {g:sink+1+i for i,g in enumerate(labels)}
    sources = {s:sink+1+len(labels)+j for j,s in enumerate(sorted(counts))}
    supply = Counter()
    admission_arcs = []
    placement = {}
    units = len(ref)-len(fixed)
    spans = dict(W=0,R=0,D=units,H=0)
    h_divisor = 0
    remaining = counts.copy()
    for i,((kind,old,pref,dur,s,protected),patients) in enumerate(groups):
        if kind==1:
            for p in patients:
                if p in ordinary:
                    remaining[rows[p]["score"]] -= 1
        if kind==2 and patients[0] in aged:
            remaining[s] -= len(patients)
    if any(n<0 for n in remaining.values()):
        return None
    minima = {}
    for i,((kind,old,pref,dur,s,protected),patients) in enumerate(groups):
        size = len(patients)
        if kind==2 and patients[0] not in aged:
            size = min(size,remaining[s])
            if not size:
                continue
            for charge,count in Counter(charges[p] for p in patients[:size]).items():
                minima[s] = min(minima.get(s,charge),charge)
                admission_arcs.append((s,i,count,charge))
        else:
            supply[i] = size
        spans["R"] += size*int(old is not None)
        if not labels:
            return None
        for g in labels:
            mismatch = int(pref!=g)
            h = mismatch*dur*(100+pressure.get(g,0))
            h_divisor = gcd(h_divisor,h)
            placement[i,g] = (min(size,free[g]),int(old is not None and old!=g),mismatch,h)
        spans["H"] += size*max(placement[i,g][-1] for g in labels)
    for s,n in remaining.items():
        if n:
            if s not in minima:
                return None
            supply[sources[s]] = n
    if sum(supply.values())!=units:
        return None
    h_divisor = h_divisor or 1
    spans["H"] //= h_divisor
    spans["W"] = sum(c*(price-minima[s]) for s,i,c,price in admission_arcs)
    factors = {}
    width = 1
    for letter in reversed(order):
        factors[letter] = width
        width *= spans[letter]+1
    # Stay well within the integer range even for OR-Tools' internal scaling.
    if width*(len(groups)+len(labels)+len(counts)+2) >= 1<<58:
        return None
    net = min_cost_flow.SimpleMinCostFlow()
    for node,amount in supply.items():
        net.set_node_supply(node,amount)
    net.set_node_supply(sink,-units)
    for g,node in destinations.items():
        net.add_arc_with_capacity_and_unit_cost(node,sink,free[g],0)
    for s,i,c,price in admission_arcs:
        net.add_arc_with_capacity_and_unit_cost(sources[s],i,c,(price-minima[s])*factors["W"])
    arcs = {}
    for (i,g),(c,r,d,h) in placement.items():
        weight = r*factors["R"]+d*factors["D"]+(h//h_divisor)*factors["H"]
        arcs[i,g] = net.add_arc_with_capacity_and_unit_cost(i,destinations[g],c,weight)
    if net.solve()!=net.OPTIMAL:
        return None
    selected = fixed.copy()
    for i,(_,patients) in enumerate(groups):
        pos = 0
        for g in labels:
            if (i,g) in arcs:
                stop = pos+net.flow(arcs[i,g])
                selected.update((p,g) for p in patients[pos:stop])
                pos = stop
    cost = sum(charges[p] for p in selected.keys() & ordinary)
    r = sum(net.flow(a)*placement[e][1] for e,a in arcs.items())
    d = sum(rows[p]["zone"]!=g for p,g in selected.items())
    h = sum(net.flow(a)*placement[e][-1] for e,a in arcs.items())
    return (cost,r,d,h),selected,net,set(arcs.values())


def certified_improve(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,pressure,
                      forecast,rmax,dmax,stats):
    """Return an exact result or invoke the original solver with intact inputs."""
    def fallback(reason):
        stats["certificate"] = reason
        return original_improve(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,pressure,
                                forecast,rmax,dmax,stats)
    if cap not in (0,1) or cutoff is None or any(value<0 for value in pressure.values()):
        return fallback("generic")
    reference_cost = sum(cost[p] for p in ref.keys() & ordinary)
    options = quota_options(rows,ref,ordinary,cutoff,cap,prev,age_guard,cost)
    problem = None
    best = None
    unresolved = []
    for bound,loss,counts,aged in options:
        if bound>=reference_cost or (best and (bound,loss)>best[0][:2]):
            continue
        if problem is None:
            problem = grouped_problem(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,forecast,rmax)
        # D first gives a rigorous bound on feasibility; when D is fixed at its
        # ceiling the cheapest W on that face bounds the original problem.
        solved = False
        for order in ("DWRH","DRWH","WRDH"):
            result = pattern_flow(problem,counts,aged,cost,pressure,ref,prev,rows,ordinary,order)
            if result is None:
                break
            (w,r,d,h),selection,flow,arcs = result
            if order[0]=="D" and d>dmax:
                solved = True
                break
            if order=="DWRH" and d==dmax:
                bound = max(bound,w)
                if w>=reference_cost:
                    solved = True
                    break
            if order=="DRWH" and d==dmax and r>rmax:
                solved = True
                break
            if order=="WRDH":
                bound = max(bound,w)
            pinned = order=="WRDH" or (d==dmax and (order=="DWRH" or r==rmax))
            if pinned and d<=dmax and r<=rmax:
                objective = (w,loss,r,d,h)
                if w<reference_cost and (best is None or objective<best[0]):
                    best = (objective,selection,flow,arcs)
                elif best and objective==best[0]:
                    unresolved.append((w,loss))
                solved = True
                break
            if order=="DWRH" and d<dmax:
                continue
        if not solved:
            unresolved.append((bound,loss))
    if any(w<reference_cost and (best is None or (w,loss)<=best[0][:2]) for w,loss in unresolved):
        return fallback("bounded")
    if best is None:
        stats["path"] = "default_bound" if problem is None else "default_infeasible"
        stats["certificate"] = "prefix" if problem is None else "network_bound"
        return ref
    _,selection,flow,arcs = best
    if not unique_allocation(flow,arcs):
        return fallback("tie")
    stats["path"] = "improved"
    stats["certificate"] = "unique_flow"
    return _assign_beds(selection,zones,prev)

