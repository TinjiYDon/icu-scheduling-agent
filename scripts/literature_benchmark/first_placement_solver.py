"""Exact initial ward placement under assignment-dependent future bed shortages.

All occupancy and demand forecasts use thousandths of a bed. Occupancy of
today's selected patients blocks space for either priority class. A waiting
patient contributes queue demand only if not selected. No realized future
events are read. This is a deterministic projection, not a recourse optimum.
"""
from collections import Counter
from numbers import Integral

from ortools.sat.python import cp_model

from balanced_roster_solver import _costs, _eligible, _groups, _values
from evaluation import check_assignment
from exact import _assign_beds, _check_input


HINGES = (0, 1000, 2000, 4000)


def _penalty(u):
    return sum(max(0, u-k) for k in HINGES)


def _validate_projection(q, zones, by_id, prev):
    n = len(q["horizons"])
    if q["capacity"] != dict(Counter(zones.values())) or len(q["weights"]) != n:
        raise ValueError("Projection differs from physical capacity or horizon grid")
    if any(not isinstance(w, Integral) or w <= 0 for w in q["weights"]):
        raise ValueError("Expected positive integer projection weights")
    for key, domain in (("survival", by_id), ("queue_demand", by_id.keys()-prev.keys()),
                        ("arrival_total", q["capacity"]), ("arrival_high", q["capacity"])):
        for p in domain:
            a = q[key][p]
            if len(a) != n or any(not isinstance(v, Integral) or v < 0 or
                                  (key in ("survival", "queue_demand") and v > 1000) for v in a):
                raise ValueError("Invalid " + key + " projection")
    for g in q["capacity"]:
        if any(a > b for a, b in zip(q["arrival_high"][g], q["arrival_total"][g])):
            raise ValueError("High demand exceeds all demand")


def _physical(by_id, groups, zones, prev, plan, pressure, costs, q, objective_mode):
    """Rebuild the objective from beds without using any CP variables."""
    v = _values(by_id, groups, zones, prev, plan, pressure, costs, "risk")
    first = {p for p in plan.keys()-prev.keys() if zones[plan[p]] == by_id[p]["zone"]}
    v.update({k+"_first_matches": len(first & members) for k, members in groups.items()})
    v["first_matches"] = len(first)
    high, total = 0, 0
    for j, weight in enumerate(q["weights"]):
        blocked = Counter()
        queue = Counter()
        urgent = Counter()
        for p, b in plan.items():
            blocked[zones[b]] += int(q["survival"][p][j])
        for p in by_id.keys()-plan.keys():
            g = by_id[p]["zone"]
            queue[g] += int(q["queue_demand"][p][j])
            if p in groups["high"]:
                urgent[g] += int(q["queue_demand"][p][j])
        for g, cap in q["capacity"].items():
            net = blocked[g]-1000*cap
            high += int(weight)*_penalty(net+urgent[g]+int(q["arrival_high"][g][j]))
            total += int(weight)*_penalty(net+queue[g]+int(q["arrival_total"][g][j]))
    v.update(shortage_high=high, shortage_total=total, shortage=3*high+total)
    primary = (-v["high_first_matches"], -v["first_matches"])
    if objective_mode == "first":
        primary += (v["shortage"],)
    elif objective_mode == "forecast":
        primary = (v["shortage"],) + primary
    else:
        raise ValueError("Unknown objective order")
    v["objective"] = primary + (v["R"], v["D"], v["exposure"], v["waiting_cost"], -v["score"])
    return v


def first_values(rows, zones, prev, assignment, anchor, pressure, knots, admitted, tick,
                 move_counts, *, projection, objective_mode="first"):
    by_id = {r["pid"]: r for r in rows}
    groups = _groups(by_id)
    costs = _costs(by_id, assignment.keys() | anchor.keys(), zones, prev, anchor, knots,
                   admitted, tick, move_counts, groups["high"])
    return _physical(by_id, groups, zones, prev, assignment, pressure, costs, projection, objective_mode)


def _shortage_terms(model, q, pref, pending, high, locks, selected, x, wards, patients):
    """Epigraph of sum of positive parts. Omit affine pieces outside valid bounds."""
    terms = []
    upper = 0
    for g in wards:
        locked = [p for p, dest in locks.items() if dest == g]
        queue = sorted(p for p in pending if pref[p] == g)
        capacity = 1000*q["capacity"][g]
        for j, weight in enumerate(q["weights"]):
            occupied = sum(int(q["survival"][p][j]) for p in locked)
            net = occupied-capacity + sum(int(q["survival"][p][j])*x[p, g] for p in patients)
            for kind, factor in (("high", 3), ("total", 1)):
                scale = int(weight)*factor
                future = int(q["arrival_"+kind][g][j])
                active = [p for p in queue if kind == "total" or p in high]
                potential = sum(int(q["queue_demand"][p][j]) for p in active)
                excess = net + future + potential - sum(
                    int(q["queue_demand"][p][j])*selected[p] for p in active if p in selected)
                # A ward never exceeds capacity at time zero. All survival fractions
                # are <=1. Hence even potential+future is a valid upper bound.
                lo, hi = occupied-capacity+future, potential+future
                upper += scale*_penalty(hi)
                if hi <= 0:
                    continue
                if all(k <= lo or k >= hi for k in HINGES):
                    terms.append(scale*sum(excess-k for k in HINGES if k < hi))
                    continue
                y = model.new_int_var(0, _penalty(hi), "")
                for i, k in enumerate(HINGES):
                    if k < hi and (i+1 == len(HINGES) or HINGES[i+1] > lo):
                        model.add(y >= (i+1)*excess-sum(HINGES[:i+1]))
                terms.append(scale*y)
    # Omitted wards have no open slots. Any roster change affects the unselected
    # queue there, so callers must include even wards with zero remaining capacity.
    return sum(terms), upper


def _recover(model, goals, certified, hint, failed_stage, original_status):
    """Recover only after the original packed solve ran out of search budget.

    The packed first objective uses strict radices. Every one of its optima
    has identical values for all five component goals. Retaining their values
    separately avoids a large-coefficient equality in the secondary solve.
    Initial hints do not constrain the feasible set.
    """
    record = dict(failed_stage=failed_stage, original_status=original_status, stages=[])
    for (_, goal), value in zip(goals, certified):
        model.add(goal == value)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 2
    solver.parameters.max_deterministic_time = 1
    for name, goal in goals[len(certified):]:
        if hint is not None:
            model.clear_hints()
            for index, value in enumerate(hint):
                model.add_hint(model.get_int_var_from_proto_index(index), value)
        model.minimize(goal)
        status = solver.solve(model)
        record["stages"].append(dict(goal=name, status=solver.status_name(status)))
        if status in (cp_model.UNKNOWN, cp_model.FEASIBLE):
            return None, record
        if status != cp_model.OPTIMAL:
            raise AssertionError(f"First placement recovery contradicted witness: {solver.status_name(status)}")
        model.add(goal == solver.value(goal))
        hint = list(solver.response_proto.solution)
    return solver, record


def solve_first(rows, zones, prev, anchor, clinical, M, pressure, knots, admitted,
                tick, move_counts, *, cutoff, epsilon, projection, mode, objective_mode="first"):
    """Refine a feasible proactive action. Return that action unchanged on a tie.

    fixed keeps the entire roster and incumbent beds, near frees the ordinary
    admission roster, joint also frees destinations of anchor movers. Matched
    incumbents in their original wards and all protected anchor matches are locked.
    """
    _check_input(rows, zones, prev, M)
    if (mode not in ("fixed", "near", "joint") or type(epsilon) is not int or epsilon < 0 or
            (cutoff is not None and (type(cutoff) is not int or not 0 <= cutoff <= 12))):
        raise ValueError("Invalid placement controls")
    for plan in (clinical, anchor):
        check_assignment(rows, zones, prev, M, plan)
    by_id = {r["pid"]: r for r in rows}
    _validate_projection(projection, zones, by_id, prev)
    groups = _groups(by_id)
    high, protected = groups["high"], groups["protected"]
    pref = {p: r["zone"] for p, r in by_id.items()}
    score = {p: r["score"] for p, r in by_id.items()}
    old = {p: zones[b] for p, b in prev.items()}
    base = {p: zones[b] for p, b in anchor.items()}
    pending = by_id.keys()-prev.keys()
    new = anchor.keys()-prev.keys()
    severe = new & protected
    ordinary = pending-protected
    low = new & ordinary
    if (clinical.keys() & pending & protected) != severe:
        raise ValueError("Protected admission roster changed")
    if any(not isinstance(by_id[p]["waiting_cost"], Integral) for p in pending):
        raise ValueError("Expected integer clinical costs")
    price = {p: int(by_id[p]["waiting_cost"]) for p in pending}
    if cutoff is None:
        cutoff = min((score[p] for p in clinical.keys() & ordinary), default=0)
    ceiling = sum(price[p] for p in clinical.keys() & ordinary) + epsilon
    floor = sum(score[p] for p in low)
    if sum(price[p] for p in low) > ceiling:
        raise ValueError("Anchor exceeds absolute clinical waiting-cost allowance")
    options = low if mode == "fixed" else _eligible(ordinary, score, price, len(low), cutoff, floor, ceiling)
    if not low <= options:
        raise ValueError("Anchor absent from ordinary roster neighborhood")
    aged = {p for p in ordinary if by_id[p].get("wait_steps", 0) >= 6}
    locked = {p: base[p] for p in prev if mode != "joint" or anchor[p] == prev[p]}
    locked.update({p: base[p] for p in anchor.keys() & protected if base[p] == pref[p]})
    required = prev.keys() | severe
    candidates = required | options
    costs = _costs(by_id, candidates, zones, prev, anchor, knots, admitted, tick, move_counts, high)

    def values(plan):
        return _physical(by_id, groups, zones, prev, plan, pressure, costs, projection, objective_mode)

    ref = values(anchor)

    def verify(plan, v):
        f = check_assignment(rows, zones, prev, M, plan)
        incoming = plan.keys()-prev.keys()
        lowest = min((score[p] for p in incoming), default=13)
        return ((f[4], f[5]) == (v["D"], v["R"]) and v["D"] <= ref["D"] and v["R"] <= ref["R"]
                and all(zones[plan[p]] == dest for p, dest in locked.items())
                and all(plan[p] == b or (old[p] != pref[p] and zones[plan[p]] != old[p]
                                         and mode == "joint" and anchor[p] != b)
                        or (mode != "joint" and plan[p] == anchor[p] and old[p] != pref[p]
                            and zones[plan[p]] != old[p]) for p, b in prev.items())
                and incoming & protected == severe and (mode != "fixed" or incoming == new)
                and all(score[p] >= cutoff-1 for p in incoming & ordinary)
                and all(score[p] <= lowest for p in aged-incoming)
                and v["score"] >= ref["score"] and sum(price[p] for p in incoming & ordinary) <= ceiling
                and all(v[g+"_first_matches"] >= ref[g+"_first_matches"]
                        and v[g+"_matches"] >= ref[g+"_matches"] and v[g+"_moves"] <= ref[g+"_moves"]
                        for g in groups))

    if not verify(anchor, ref):
        raise ValueError("Inadmissible first-placement anchor")
    caps = Counter(zones.values())
    caps.subtract(locked.values())
    patients = sorted(candidates-locked.keys())
    wards = sorted(caps)
    if not patients or (options == low and (sum(c > 0 for c in caps.values()) <= 1
                                            or ref["D"] == 0)):
        return dict(**ref, anchor=ref, assignment=dict(anchor), solver="fixed", status="OPTIMAL")
    model = cp_model.CpModel()
    x = {(p, g): model.new_bool_var("") if caps[g] else 0 for p in patients for g in wards}
    selected = {p: 1 for p in locked}
    for p in patients:
        selected[p] = 1 if p in required or options == low else model.new_bool_var("")
        model.add(sum(x[p, g] for g in wards) == selected[p])
    for g in wards:
        model.add(sum(x[p, g] for p in patients) <= caps[g])
    choices = sorted(options)
    raw = sum(score[p]*selected[p] for p in choices)
    price_expr = sum(price[p]*selected[p] for p in choices)
    model.add(sum(selected[p] for p in choices) == len(low))
    model.add(raw >= floor)
    model.add(price_expr <= ceiling)
    for s in sorted({score[p] for p in aged}):
        lower = sum(selected[p] for p in sorted(options | severe) if score[p] < s)
        for p in sorted(aged):
            if score[p] == s:
                model.add(lower <= len(new)*selected.get(p, 0))

    match = {p: int(locked[p] == pref[p]) if p in locked else x.get((p, pref[p]), 0)
             for p in sorted(candidates)}
    for g, members in groups.items():
        model.add(sum(m for p, m in match.items() if p in members) >= ref[g+"_matches"])
        model.add(sum(m for p, m in match.items() if p in members and p in pending)
                  >= ref[g+"_first_matches"])
    r = sum(int(locked[p] != old[p]) if p in locked else 1-x[p, old[p]] for p in sorted(prev))
    d = len(anchor)-sum(match.values())
    first = sum(m for p, m in match.items() if p in pending)
    first_high = sum(m for p, m in match.items() if p in severe and p in high)
    shortage, upper = _shortage_terms(model, projection, pref, pending, high, locked,
                                      selected, x, wards, patients)
    first_key = (len(new)-first_high)*(len(new)+1) + len(new)-first
    lead = (first_key*(upper+1)+shortage if objective_mode == "first"
            else shortage*(len(new)+1)**2+first_key)
    movement = r*(len(anchor)+1)+d
    burden, disruption, _, _ = costs
    h = sum(v*(burden[p]*(100+pressure.get(g, 0))*int(g != pref[p])
               + disruption[p]*int(p in old and g != old[p])) for (p, g), v in x.items())
    spread = len(low)*(max(price[p] for p in choices)-min(price[p] for p in choices)) if low else 0
    tail = (h*(spread+1)+price_expr)*(3*len(low)+1)-raw
    # Every movable patient is an anchor mover. Thus no group move count
    # can increase. The movement radix uses its feasible upper bound.
    stages = [lead*((ref["R"]+1)*(len(anchor)+1))+movement, tail]
    for (p, g), v in x.items():
        if caps[g]:
            model.add_hint(v, int(base.get(p) == g))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    primary = [("high_first", -first_high), ("first", -first)]
    if objective_mode == "first":
        primary.append(("shortage", shortage))
    else:
        primary.insert(0, ("shortage", shortage))
    primary.extend([("moves", r), ("mismatch", d)])
    goals = primary + [("exposure", h), ("price", price_expr), ("negative_score", -raw)]
    certified, hint, recovery = [], None, None
    for j, expr in enumerate(stages):
        model.minimize(expr)
        status = solver.solve(model)
        if status in (cp_model.UNKNOWN, cp_model.FEASIBLE):
            if status == cp_model.FEASIBLE:
                hint = list(solver.response_proto.solution)
            if j:
                # Replace only the packed optimum equality, not any input
                # constraint. The unpacked optimum is fixed inside _recover.
                packed_optimum.proto.clear_linear()
            solver, recovery = _recover(model, goals, certified, hint, j, solver.status_name(status))
            if solver is None:
                return dict(**ref, anchor=ref, assignment=dict(anchor), solver="first_reference",
                            status="UNRESOLVED", recovery=recovery)
            break
        if status != cp_model.OPTIMAL:
            raise AssertionError(f"First placement contradicted witness: {solver.status_name(status)}")
        if j+1 < len(stages):
            certified = [solver.value(goal) for _, goal in primary]
            hint = list(solver.response_proto.solution)
            packed_optimum = model.add(expr == solver.value(expr))
    dest = {p: g for (p, g), v in x.items() if solver.value(v)}
    plan = _assign_beds({**locked, **dest}, zones, prev)
    if mode != "joint":
        # Preserve exact anchor beds including incumbent moves, then lift only
        # the newly admitted patients into free physical beds.
        plan = _assign_beds({**locked, **dest}, zones, {p: anchor[p] for p in prev})
    v = values(plan)
    if not verify(plan, v) or v["objective"] > ref["objective"]:
        raise AssertionError("Placement optimum failed the physical checks")
    if v["objective"] == ref["objective"]:
        plan, v = dict(anchor), ref
    answer = dict(**v, anchor=ref, assignment=plan, solver="first_cp_sat", status="OPTIMAL")
    if recovery is not None:
        answer["recovery"] = recovery
    return answer
