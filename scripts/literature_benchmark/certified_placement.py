"""Certificate for the last placement step of the frozen ICU research policy."""
from collections import Counter

from balanced_proactive_solver import solve_proactive, _proactive_values, _pressure_cost
from balanced_roster_solver import _groups, _eligible, _costs
from evaluation import check_assignment


def no_negative_cycle(arcs, vertices):
    """Exact shortest paths on wards plus a rejection vertex. Python integers only."""
    # A new zero-cost supersource can reach every node.
    distance = dict.fromkeys(vertices,0)
    for _ in range(len(distance)):
        changed = False
        for (i,j),cost in arcs.items():
            if distance[j]>distance[i]+cost:
                distance[j] = distance[i]+cost
                changed = True
        if not changed:
            return True
    return False


def certificate(rows,zones,prev,clinical,risk,M,pressure,knots,admitted,tick,move_counts,
                *,epsilon,cutoff,high_dest_pressure,guard):
    """Return the risk anchor only if provably optimal, else defer to CP-SAT.

    Called *inside* the frozen placement policy, after the pressure frontier
    and fixed-roster solver. The guard belongs to this exact decision.
    """
    f = check_assignment(rows,zones,prev,M,risk)
    if f[1]!=guard["priority_optimum"] or risk.keys()!=clinical.keys():
        return None
    if (f[5],f[4]) not in {(v["R"],v["D"]) for v in guard["frontier"]}:
        return None
    by = {r["pid"]:r for r in rows}
    groups = _groups(by)
    protected = groups["protected"]
    old = {p:zones[b] for p,b in prev.items()}
    base = {p:zones[b] for p,b in risk.items()}
    pref = {p:r["zone"] for p,r in by.items()}
    ordinary = groups["ordinary"]-prev.keys()
    selected = ordinary & risk.keys()
    price = {p:int(by[p]["waiting_cost"]) for p in ordinary}
    score = {p:by[p]["score"] for p in ordinary}
    floor = sum(score[p] for p in selected)
    threshold = min((score[p] for p in selected),default=0)
    if selected and cutoff is not None and cutoff!=threshold:
        return None
    if any(old[p]==base[p] and risk[p]!=b for p,b in prev.items()):
        return None
    if selected and max((score[p] for p in ordinary-selected),default=-1)>threshold:
        return None
    eligible = _eligible(ordinary,score,price,len(selected),threshold,floor,
                         sum(price[p] for p in selected)+epsilon)
    eligible = {p for p in eligible if score[p]>=threshold}
    if not selected<=eligible:
        return None
    candidates = risk.keys() | eligible
    costs = _costs(by,candidates,zones,prev,risk,knots,admitted,tick,move_counts,groups["high"])
    anchor = _proactive_values(by,groups,zones,prev,risk,pressure,costs,high_dest_pressure)
    locked = {p:g for p,g in old.items() if g==pref[p]}
    locked.update({p:pref[p] for p in risk.keys() & protected if base[p]==pref[p]})
    if any(p in protected and zones[b]==pref[p] and base[p]!=pref[p] for p,b in clinical.items()):
        return None
    if any(base[p]!=g for p,g in locked.items()):
        return None
    forced = {p for p in locked.keys() & prev.keys() if locked[p]!=old[p]}
    for name,members in groups.items():
        if len(forced & members)==anchor[name+"_moves"]:
            locked.update((p,old[p]) for p in (prev.keys() & members)-locked.keys())
    if any(base[p]!=g for p,g in locked.items()):
        return None
    residual = Counter(zones.values())
    residual.subtract(locked.values())
    labels = sorted(g for g in residual if residual[g])
    demand = Counter(base[p] for p in risk.keys()-locked.keys())
    burden,disruption,release,_ = costs
    reject = object()
    spread = 1+sum(abs(price[p]) for p in eligible)
    # All feasible solutions have the same R and D on this frontier face.
    # In the relaxation compare D, R, exposure, price in that order.
    penalties = {}
    for p in candidates-locked.keys():
        for g in labels:
            if p in protected and pref[p]==g:
                continue  # all already matched protected patients were locked
            moved = int(p in old and old[p]!=g)
            missed = int(pref[p]!=g)
            exposure = moved*disruption[p]
            if missed:
                exposure += burden[p]*(100+pressure.get(g,0))
                exposure += _pressure_cost(p,g,protected,release,high_dest_pressure)
            penalties[p,g] = missed,moved,exposure
    exposure_scale = 1+sum(v[2] for v in penalties.values())
    unit = len(risk)+1
    arcs = {}

    def relax(i,j,value):
        if i!=j and ((i,j) not in arcs or value<arcs[i,j]):
            arcs[i,j] = value

    for p in candidates-locked.keys():
        current = base.get(p,reject)
        values = {}
        if p in eligible and score[p]==threshold:
            values[reject] = 0
        for g in labels:
            if (p,g) in penalties:
                miss,move,h = penalties[p,g]
                values[g] = ((miss*unit+move)*exposure_scale+h)*spread+price.get(p,0)
        if current not in values:
            return None
        for g,value in values.items():
            relax(current,g,value-values[current])
    for g in labels:
        if demand[g]<residual[g]:
            for j in labels:
                relax(g,j,0)  # empty beds move only among real wards
    if no_negative_cycle(arcs,[*labels,reject]):
        return dict(**anchor,anchor=anchor,assignment=dict(risk),solver="ward_cycle",status="OPTIMAL")
    return None


def solve_final(guard,stats,*args,**kwargs):
    """Only placement with zero group slack has the required constant face."""
    if (kwargs.get("mode")=="placement" and not kwargs.get("lower_match_slack",0)
            and not kwargs.get("mismatch_slack",0) and guard.get("raw_loss_score")==0):
        attempt = certificate(*args,epsilon=kwargs["epsilon"],cutoff=kwargs.get("cutoff"),
                              high_dest_pressure=kwargs["high_dest_pressure"],guard=guard)
        if attempt is not None:
            stats["ward_cycle"] += 1
            return attempt
    stats["original_final"] += 1
    return solve_proactive(*args,**kwargs)

