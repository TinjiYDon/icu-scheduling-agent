"""Two-resource lower bounds for exact assignment on the frozen waiting model."""
from collections import Counter
from itertools import combinations
from math import gcd

from ortools.graph.python import min_cost_flow

from certified_policy import lift
from certified_waiting import grouped_problem, quota_options, unique_allocation
from waiting_model import _improve as original_improve
from terminal_projection import project


def dual_vertex(points, rcap, dcap, radius):
    """Maximize the current finite-cut envelope over a bounded triangle.

    Return integer numerator coefficients u,v and common denominator q.
    No floating-point LP tolerances enter a pruning decision.
    """
    planes = [(w,r-rcap,d-dcap) for w,r,d in points]
    lines = [(1,0,0),(0,1,0),(1,1,radius)]
    lines.extend((r-x,d-y,z-w) for (w,r,d),(z,x,y) in combinations(planes,2))
    answer = (0,0,1)
    best,den = min(w for w,r,d in planes),1
    for (a,b,c),(e,f,g) in combinations(lines,2):
        q = a*f-b*e
        if not q:
            continue
        u,v = c*f-b*g,a*g-e*c
        if q<0:
            u,v,q = -u,-v,-q
        if min(u,v)<0 or u+v>radius*q:
            continue
        value = min(q*w+u*r+v*d for w,r,d in planes)
        if value*den>best*q:
            best,den = value,q
            common = gcd(u,v,q)
            answer = (u//common,v//common,q//common)
    return answer


def build_oracle(problem,counts,aged,charges,pressure,ref,prev,rows,ordinary):
    """Prepare the archived grouped network once per grade vector."""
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
    size_factor = len(groups)+len(labels)+len(counts)+2

    def run(order, multiplier=None):
        # Pack the original tie levels below the scalar Lagrangian cost.
        factors = {}
        width = 1
        for letter in reversed(order):
            factors[letter] = width
            width *= spans[letter]+1
        if multiplier is not None:
            u,v,q = multiplier
            factors["W"] = q*width
            factors["R"] += u*width
            factors["D"] += v*width
            width *= 1+q*spans["W"]+u*spans["R"]+v*spans["D"]
        if width*size_factor >= 1<<59:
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
        r = h = 0
        for i,(_,patients) in enumerate(groups):
            pos = 0
            for g in labels:
                if (i,g) not in arcs:
                    continue
                amt = net.flow(arcs[i,g])
                if amt:
                    selected.update((p,g) for p in patients[pos:pos+amt])
                    pos += amt
                    r += amt*placement[i,g][1]
                    h += amt*placement[i,g][3]
        w = sum(charges[p] for p in selected.keys() & ordinary)
        d = sum(rows[p]["zone"]!=g for p,g in selected.items())
        return (w,r,d,h),selected,net,set(arcs.values())
    return run,spans["W"]+1

def prove(oracle, rcap, dcap, cutoff, counts):
    """Return (proved, result or None). None if unable to win this comparison."""
    if oracle is None:
        return False,None
    run,radius = oracle
    points = []
    for order in ("DRWH","DWRH","WRDH"):
        if order=="DWRH" and points[0][2]<dcap:
            continue
        sol = run(order)
        if sol is None:
            return False,None
        w,r,d,h = sol[0]
        points.append((w,r,d))
        if order=="DRWH":
            if d>dcap or (d==dcap and r>rcap):
                return True,None
            if d==dcap and r==rcap:
                counts["both_pinned"] += 1
                return True,sol
        if order in ("DWRH","WRDH"):
            if w>=cutoff:
                return True,None
            if d<=dcap and r<=rcap:
                return True,sol

    counts["dual_try"] += 1
    visited = {(0,0,1)}
    # Every multiplier is a separate valid bound. Stopping early is safe.
    for _ in range(4):
        uvq = dual_vertex(points,rcap,dcap,radius)
        if uvq in visited:
            break
        visited.add(uvq)
        sol = run("RDH",uvq)
        if sol is None:
            break
        w,r,d,h = sol[0]
        points.append((w,r,d))
        u,v,q = uvq
        violation = u*(r-rcap)+v*(d-dcap)
        if q*w+violation>q*(cutoff-1):
            counts["dual_prune"] += 1
            return True,None
        if r<=rcap and d<=dcap and violation==0:
            counts["dual_exact"] += 1
            return True,sol
    return False,None


def improve(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,pressure,
            forecast,rmax,dmax,stats,*,terminal,counts):
    def fallback(reason):
        counts[reason] += 1
        return original_improve(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,pressure,
                                forecast,rmax,dmax,stats)
    if cap not in (0,1) or cutoff is None:
        return fallback("generic")
    if terminal and cap==0:
        stats["path"] = "terminal_fixed"
        counts["terminal_fixed"] += 1
        return ref
    target = sum(cost[p] for p in ref.keys() & ordinary)
    options = quota_options(rows,ref,ordinary,cutoff,cap,prev,age_guard,cost)
    problem = None
    best = None
    unresolved = []
    for bound,loss,quota,aged in sorted(options,key=lambda t:(t[1],t[0])):
        # Integer cutoff: a worse score-loss tier must win strictly on cost.
        threshold = target if best is None else best[0][0]+int(loss<=best[0][1])
        if bound>=threshold:
            continue
        if problem is None:
            problem = grouped_problem(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,forecast,rmax)
        oracle = build_oracle(problem,quota,aged,cost,pressure,ref,prev,rows,ordinary)
        solved,sol = prove(oracle,rmax,dmax,threshold,counts)
        if not solved:
            unresolved.append((bound,loss))
        elif sol is not None:
            (w,r,d,h),selection,net,arcs = sol
            obj = w,loss,r,d,h
            if w<target and (best is None or obj<best[0]):
                best = obj,selection,net,arcs
            elif best and obj==best[0] and not terminal:
                unresolved.append((w,loss))
    if any(w<target and (not best or (w,l)<=best[0][:2]) for w,l in unresolved):
        if terminal:
            projected = project(rows,zones,prev,ref,cost,ordinary,options,rmax,dmax)
            if projected is not None:
                counts["terminal_projection"] += 1
                stats["path"] = "terminal_projection"
                return projected
        return fallback("bounded")
    if best is None:
        counts["retained"] += 1
        stats["path"] = "default_bound"
        return ref
    _,selection,net,arcs = best
    if terminal:
        counts["terminal_value"] += 1
    elif not unique_allocation(net,arcs):
        return fallback("tie")
    else:
        counts["unique_flow"] += 1
    stats["path"] = "improved"
    return lift(selection,zones,prev)

