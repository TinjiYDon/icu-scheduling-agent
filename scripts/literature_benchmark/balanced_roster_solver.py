"""Near-roster ward assignment with simultaneous movement and matching guards.

All references are actions evaluated on the current visible state. The clinical
action fixes protected admissions and individual protected matches. The risk
action supplies the four group bounds, a feasible witness, and frozen ward
populations for the opportunity proxy. No actual future releases are used.
"""
from collections import Counter
from math import prod
from numbers import Integral

import numpy as np
from ortools.sat.python import cp_model

from clinical_los_policy import conditional_release
from evaluation import check_assignment
from exact import _assign_beds, _check_input


_HORIZONS = np.arange(12)


def _groups(by_id):
    high = {p for p, r in by_id.items() if r["score"] >= 4}
    protected = high | {p for p, r in by_id.items() if r.get("initial_score", 0) >= 4}
    return dict(high=high, protected=protected, lower=by_id.keys()-high,
                ordinary=by_id.keys()-protected)


def _costs(by_id, candidates, zones, prev, risk, knots, admitted, tick, move_counts, high):
    burden, disruption, release, opportunity = {}, {}, {}, {}
    for p in candidates:
        age = tick - admitted[p] if p in prev else 0
        curve = conditional_release(knots, by_id[p]["clinical_cdf"], age, _HORIZONS)
        burden[p] = round(100 * float(np.sum(1 - curve)))
        release[p] = float(curve[6])
        count = move_counts.get(p, 0)
        if not isinstance(count, Integral) or count < 0:
            raise ValueError("Expected nonnegative move counts")
        disruption[p] = 10000 * (min(3, int(count)) + int(age <= 3))
    caps = Counter(zones.values())
    wards = {g: sorted(p for p, b in risk.items() if zones[b] == g) for g in caps}
    # Survive six periods and have a vacancy in the preferred ward. This is a
    # fixed additive proxy, assuming independent releases, not a return forecast.
    for p in candidates:
        g = by_id[p]["zone"]
        if not caps[g]:
            vacancy = 0.
        elif len(wards[g]) < caps[g]:
            vacancy = 1.
        else:
            vacancy = 1. - prod(1. - release[q] for q in wards[g] if q != p)
        opportunity[p] = (round(100000 * (1. - release[p]) * vacancy)
                          + 100000 * int(p in high and p not in prev))
    return burden, disruption, release, opportunity


def _values(by_id, groups, zones, prev, plan, pressure, costs, cost_mode):
    if cost_mode not in ("risk", "future"):
        raise ValueError("Unknown cost mode")
    burden, disruption, _, opportunity = costs
    new = plan.keys() - prev.keys()
    moved = {p for p, b in prev.items() if plan[p] != b}
    matched = {p for p, b in plan.items() if by_id[p]["zone"] == zones[b]}
    missing = plan.keys() - matched
    exposure = sum(burden[p] * (100 + pressure.get(zones[plan[p]], 0)) for p in missing)
    exposure += sum(disruption[p] for p in moved)
    future_cost = exposure + sum(opportunity[p] for p in missing)
    price = sum(int(by_id[p]["waiting_cost"]) for p in new)
    score = sum(by_id[p]["score"] for p in new)
    counts = {g + "_moves": len(moved & members) for g, members in groups.items()}
    counts.update({g + "_matches": len(matched & members) for g, members in groups.items()})
    objective = (len(moved), len(missing), -counts["high_matches"], -counts["protected_matches"],
                 exposure if cost_mode == "risk" else future_cost, price, -score)
    return dict(R=len(moved), D=len(missing), exposure=exposure, future_cost=future_cost,
                waiting_cost=price, score=score, objective=objective, **counts)


def balanced_values(rows, zones, prev, assignment, risk, pressure, knots, admitted,
                    tick, move_counts, *, cost_mode):
    """Reconstruct physical counts and exact integer objective on any proposed plan."""
    by_id = {r["pid"]: r for r in rows}
    groups = _groups(by_id)
    costs = _costs(by_id, assignment.keys() | risk.keys(), zones, prev, risk, knots,
                   admitted, tick, move_counts, groups["high"])
    return _values(by_id, groups, zones, prev, assignment, pressure, costs, cost_mode)


def _eligible(ordinary, score, price, count, cutoff, floor_score, ceiling):
    """Screen a candidate only if even the best remaining scores or prices fail."""
    if not count:
        return set()
    pool = sorted(p for p in ordinary if score[p] >= cutoff - 1)
    if len(pool) < count:
        raise ValueError("Inconsistent clinical cutoff")
    best_score = sorted(pool, key=score.get, reverse=True)[:count]
    best_price = sorted(pool, key=price.get)[:count]
    min_cost = sum(price[p] for p in best_price)
    max_score = sum(score[p] for p in best_score)
    return {p for p in pool if min_cost + max(0, price[p]-price[best_price[-1]]) <= ceiling
            and max_score - max(0, score[best_score[-1]]-score[p]) >= floor_score}


def solve_balanced(rows, zones, prev, clinical, risk, M, pressure, knots, admitted,
                   tick, move_counts, *, epsilon, cost_mode, lower_match_slack=0,
                   mismatch_slack=0, release_min=0., cutoff=None):
    """Exact lex(R,D,-high matches,-protected matches,cost,price,-score).

    The caller supplies the strict ordinary cutoff and already accrued allowances.
    A mismatch increase requires a strict transfer reduction and a six-period
    release probability at least release_min for every spared risk mover.
    """
    _check_input(rows, zones, prev, M)
    if (any(type(n) is not int or n < 0 for n in (epsilon, lower_match_slack, mismatch_slack))
            or not 0 <= release_min <= 1 or cost_mode not in ("risk", "future")
            or (cutoff is not None and (type(cutoff) is not int or not 0 <= cutoff <= 12))
            or any(type(v) is not int or v < 0 for v in pressure.values())):
        raise ValueError("Invalid balanced assignment controls")
    for plan in (clinical, risk):
        check_assignment(rows, zones, prev, M, plan)
    if clinical.keys() != risk.keys():
        raise ValueError("Clinical and risk rosters differ")
    by_id = {r["pid"]: r for r in rows}
    pref = {p: r["zone"] for p, r in by_id.items()}
    score = {p: r["score"] for p, r in by_id.items()}
    old = {p: zones[b] for p, b in prev.items()}
    base = {p: zones[b] for p, b in risk.items()}
    pending = by_id.keys() - prev.keys()
    if any(not isinstance(by_id[p]["waiting_cost"], Integral) for p in pending):
        raise ValueError("Expected integer waiting costs")
    price = {p: int(by_id[p]["waiting_cost"]) for p in pending}
    groups = _groups(by_id)
    protected = groups["protected"]
    severe = (risk.keys() - prev.keys()) & protected
    ordinary = pending - protected
    new_low = risk.keys() & ordinary
    count = len(new_low)
    if cutoff is None:
        cutoff = min((score[p] for p in new_low), default=0)
    floor_score = sum(score[p] for p in new_low)
    ceiling = sum(price[p] for p in new_low) + epsilon
    possible = _eligible(ordinary, score, price, count, cutoff, floor_score, ceiling)
    aged = {p for p in ordinary if by_id[p].get("wait_steps", 0) >= 6}
    required = set(prev) | severe
    candidates = required | possible
    if not new_low <= possible:
        raise ValueError("Ordinary cutoff excludes risk witness")
    costs = _costs(by_id, candidates, zones, prev, risk, knots, admitted, tick, move_counts,
                   groups["high"])
    burden, disruption, release, opportunity = costs

    def values(plan):
        return _values(by_id, groups, zones, prev, plan, pressure, costs, cost_mode)

    anchor = values(risk)
    locks = {p: pref[p] for p, b in clinical.items()
             if old.get(p) == pref[p] or (p in protected and zones[b] == pref[p])}
    risk_movers = {p for p in prev if old[p] != base[p]}
    forced = {p for p in locks if p in prev and old[p] != locks[p]}
    for g, members in groups.items():
        if len(forced & members) == anchor[g+"_moves"]:
            locks.update({p: old[p] for p in (prev.keys() & members)-locks.keys()})
    slack = dict(high=0, protected=0, lower=lower_match_slack, ordinary=lower_match_slack)

    def verify(plan, v):
        f = check_assignment(rows, zones, prev, M, plan)
        new = plan.keys() - prev.keys()
        lowest = min((score[p] for p in new), default=13)
        spared = {p for p in risk_movers if plan[p] == prev[p]}
        return ((v["D"], v["R"]) == (f[4], f[5])
                and new & protected == severe and len(new & ordinary) == count
                and all(score[p] >= cutoff-1 for p in new & ordinary)
                and all(score[p] <= lowest for p in aged-new)
                and all(zones[plan[p]] == g for p, g in locks.items())
                and all(plan[p] == b or zones[plan[p]] != old[p] for p, b in prev.items())
                and all(v[g+"_moves"] <= anchor[g+"_moves"]
                        and v[g+"_matches"] >= anchor[g+"_matches"]-slack[g] for g in groups)
                and v["score"] >= anchor["score"] and v["waiting_cost"] <= anchor["waiting_cost"]+epsilon
                and v["D"] <= anchor["D"] + mismatch_slack
                and (v["D"] <= anchor["D"] or (v["R"] < anchor["R"]
                     and all(release[p] >= release_min for p in spared))))

    if not verify(risk, anchor):
        raise ValueError("Risk witness violates clinical, matching or age guards")
    caps = Counter(zones.values())
    caps.subtract(locks.values())
    wards = sorted(g for g in caps if caps[g])
    patients = sorted(candidates - locks.keys())
    if not patients or (len(wards) == 1 and possible == new_low):
        return dict(**anchor, anchor=anchor, assignment=dict(risk), solver="fixed", status="OPTIMAL")

    model = cp_model.CpModel()
    x = {(p, g): model.new_bool_var("") for p in patients for g in wards}
    selected = {p: 1 for p in locks}
    for p in patients:
        selected[p] = 1 if p in required else model.new_bool_var("")
        model.add(sum(x[p, g] for g in wards) == selected[p])
    for g in wards:
        model.add(sum(x[p, g] for p in patients) <= caps[g])
    options = sorted(possible)
    model.add(sum(selected[p] for p in options) == count)
    raw = sum(score[p] * selected[p] for p in options)
    price_expr = sum(price[p] * selected[p] for p in options)
    model.add(raw >= floor_score)
    model.add(price_expr <= ceiling)
    for s in sorted({score[p] for p in aged}):
        lower = sum(selected[p] for p in sorted(possible | severe) if score[p] < s)
        for p in sorted(aged):
            if score[p] == s:
                model.add(lower <= (count + len(severe)) * selected.get(p, 0))

    moves = {p: 1 - x.get((p, old[p]), 0) if p not in locks else int(locks[p] != old[p])
             for p in sorted(prev)}
    match = {p: x.get((p, pref[p]), 0) if p not in locks else int(locks[p] == pref[p])
             for p in sorted(candidates)}
    matches = {}
    for g, members in groups.items():
        model.add(sum(v for p, v in moves.items() if p in members) <= anchor[g+"_moves"])
        matches[g] = sum(v for p, v in match.items() if p in members)
        model.add(matches[g] >= anchor[g+"_matches"] - slack[g])
    r = sum(moves.values())
    d = len(risk) - sum(match.values())
    if mismatch_slack and lower_match_slack and anchor["R"]:
        defer = model.new_bool_var("")
        model.add(d <= anchor["D"] + mismatch_slack * defer)
        model.add(r <= anchor["R"] - defer)
        for p in sorted(risk_movers):
            if release[p] < release_min:
                model.add(moves[p] >= defer)
    else:
        model.add(d <= anchor["D"])

    # Radix bounds apply to feasible plans. Fixed severe and locked costs cancel.
    unit = len(risk) + 1
    primary = ((r * unit + d) * unit - matches["high"]) * unit - matches["protected"]
    penalties = {(p, g): (burden[p] * (100 + pressure.get(g, 0))
                           + (opportunity[p] if cost_mode == "future" else 0)) * int(g != pref[p])
                 + disruption[p] * int(p in old and g != old[p]) for p, g in x}
    h = sum(penalties[e] * v for e, v in x.items())
    spread = count * (max(price[p] for p in options) - min(price[p] for p in options)) if count else 0
    scale = 3 * count + 1
    secondary = (h * (spread + 1) + price_expr) * scale - raw
    # Split the objectives when the combined coefficients could be large.
    bound = (sum(penalties.values()) * (spread+1) + sum(abs(price[p]) for p in options) + 1) * scale
    if bound >= 1 << 46:
        stages = [primary, h, price_expr, -raw]
    elif bound * unit**4 < 1 << 44:
        stages = [primary * (bound+1) + secondary]
    else:
        stages = [primary, secondary]
    for (p, g), v in x.items():
        model.add_hint(v, int(base.get(p) == g))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    for j, expr in enumerate(stages):
        model.minimize(expr)
        status = solver.solve(model)
        if status != cp_model.OPTIMAL:
            raise RuntimeError(f"Uncertified balanced assignment: {solver.status_name(status)}")
        if j + 1 < len(stages):
            model.add(expr == solver.value(expr))
    chosen = {p: g for (p, g), v in x.items() if solver.value(v)}
    plan = _assign_beds({**locks, **chosen}, zones, prev)
    v = values(plan)
    if not verify(plan, v) or v["objective"] > anchor["objective"]:
        raise AssertionError("Balanced optimum failed the physical or reference checks")
    if v["objective"] == anchor["objective"]:
        plan, v = dict(risk), anchor
    return dict(**v, anchor=anchor, assignment=plan, solver="balanced_cp_sat", status="OPTIMAL")
