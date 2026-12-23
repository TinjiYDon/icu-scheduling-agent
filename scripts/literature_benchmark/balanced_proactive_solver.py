"""Proactive destination choice and conditional deferral on a visible risk anchor.

The risk plan is always a witness. Its protected matches retain their identities
except for explicitly eligible current-high returns to a preferred ward. If any
such return is deferred, or total mismatch increases, both current-high and
overall physical transfers must strictly fall. The caller supplies the accrued
slacks and a visible-state pressure index for each destination.
"""
from collections import Counter
from numbers import Integral

from ortools.sat.python import cp_model

from balanced_roster_solver import _costs, _eligible, _groups, _values
from evaluation import check_assignment
from exact import _assign_beds, _check_input


def _pressure_cost(p, g, protected, release, high_dest_pressure):
    return round(1000 * (1.-release[p]) * high_dest_pressure.get(g, 0)) if p in protected else 0


def _proactive_values(by_id, groups, zones, prev, plan, pressure, costs, high_dest_pressure):
    values = _values(by_id, groups, zones, prev, plan, pressure, costs, "risk")
    extra = sum(_pressure_cost(p, zones[b], groups["protected"], costs[2], high_dest_pressure)
                for p, b in plan.items() if by_id[p]["zone"] != zones[b])
    objective = values["objective"]
    cost = values["exposure"] + extra
    values.update(pressure_cost=extra, proactive_cost=cost,
                  objective=(*objective[:4], cost, *objective[5:]))
    return values


def proactive_values(rows, zones, prev, assignment, risk, pressure, knots, admitted, tick,
                     move_counts, *, high_dest_pressure=None):
    """Recompute all objective values from physical beds and the visible state."""
    by_id = {r["pid"]: r for r in rows}
    groups = _groups(by_id)
    costs = _costs(by_id, assignment.keys() | risk.keys(), zones, prev, risk, knots,
                   admitted, tick, move_counts, groups["high"])
    return _proactive_values(by_id, groups, zones, prev, assignment, pressure, costs,
                             pressure if high_dest_pressure is None else high_dest_pressure)


def solve_proactive(rows, zones, prev, clinical, risk, M, pressure, knots, admitted,
                    tick, move_counts, *, epsilon, cutoff=None, mode="placement",
                    lower_match_slack=0, high_match_slack=0, mismatch_slack=0,
                    release_min=0., high_dest_pressure=None):
    """Minimize lex(R,D,-high matches,-protected matches,proactive cost,price,-score).

    Restrict any protected individual match loss to a return that can be
    deferred on the original bed. Count these individual losses even if a new
    protected match keeps the group total unchanged. In placement mode extra
    mismatches and protected match deferrals are disabled.
    """
    _check_input(rows, zones, prev, M)
    if high_dest_pressure is None:
        high_dest_pressure = pressure
    if (any(type(n) is not int or n < 0 for n in (epsilon, lower_match_slack, high_match_slack, mismatch_slack))
            or not 0 <= release_min <= 1 or mode not in ("placement", "deferral")
            or (cutoff is not None and (type(cutoff) is not int or not 0 <= cutoff <= 12))
            or any(type(v) is not int or v < 0 for a in (pressure, high_dest_pressure) for v in a.values())):
        raise ValueError("Invalid proactive assignment controls")
    if mode == "placement":
        high_match_slack = mismatch_slack = 0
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
    burden, disruption, release, _ = costs

    def values(plan):
        return _proactive_values(by_id, groups, zones, prev, plan, pressure, costs, high_dest_pressure)

    anchor = values(risk)
    high = groups["high"]
    risk_movers = {p for p in prev if old[p] != base[p]}
    matched_protected = {p for p in risk.keys() & protected if base[p] == pref[p]}
    clinical_matches = {p for p, b in clinical.items() if p in protected and zones[b] == pref[p]}
    if not clinical_matches <= matched_protected:
        raise ValueError("Risk witness lost a protected clinical match")
    eligible = {p for p in matched_protected & high & risk_movers
                if high_match_slack and release[p] >= release_min}
    locks = {p: g for p, g in old.items() if g == pref[p]}
    locks.update({p: pref[p] for p in matched_protected - eligible})
    forced = {p for p in locks if p in prev and old[p] != locks[p]}
    for g, members in groups.items():
        if len(forced & members) == anchor[g+"_moves"]:
            locks.update({p: old[p] for p in (prev.keys() & members)-locks.keys()})
    slack = dict(high=high_match_slack, protected=high_match_slack,
                 lower=lower_match_slack, ordinary=lower_match_slack)

    def verify(plan, v):
        f = check_assignment(rows, zones, prev, M, plan)
        new = plan.keys() - prev.keys()
        lowest = min((score[p] for p in new), default=13)
        spared = {p for p in risk_movers & high if plan[p] == prev[p]}
        deferred = {p for p in matched_protected if zones[plan[p]] != pref[p]}
        needs_savings = bool(deferred) or v["D"] > anchor["D"]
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
                and deferred <= (eligible & spared) and len(deferred) <= high_match_slack
                and (not needs_savings or (v["R"] < anchor["R"]
                     and v["high_moves"] < anchor["high_moves"]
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
    if (mismatch_slack or eligible) and anchor["high_moves"]:
        defer = model.new_bool_var("")
        model.add(d <= anchor["D"] + mismatch_slack * defer)
        model.add(r <= anchor["R"] - defer)
        model.add(sum(moves[p] for p in sorted(prev.keys() & high)) <= anchor["high_moves"] - defer)
        for p in sorted(risk_movers & high):
            if release[p] < release_min:
                model.add(moves[p] >= defer)
        model.add(sum(1 - match[p] for p in sorted(eligible)) <= high_match_slack * defer)
        for p in sorted(eligible):
            # A waived return can only stay in its original ward and bed.
            model.add(moves[p] == match[p])
    else:
        model.add(d <= anchor["D"])

    # Radix bounds apply to feasible plans. Fixed severe and locked costs cancel.
    unit = len(risk) + 1
    primary = ((r * unit + d) * unit - matches["high"]) * unit - matches["protected"]
    penalties = {(p, g): (burden[p] * (100 + pressure.get(g, 0))
                           + _pressure_cost(p, g, protected, release, high_dest_pressure)) * int(g != pref[p])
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
            raise RuntimeError(f"Uncertified proactive assignment: {solver.status_name(status)}")
        if j + 1 < len(stages):
            model.add(expr == solver.value(expr))
    chosen = {p: g for (p, g), v in x.items() if solver.value(v)}
    plan = _assign_beds({**locks, **chosen}, zones, prev)
    v = values(plan)
    if not verify(plan, v) or v["objective"] > anchor["objective"]:
        raise AssertionError("Proactive optimum failed the physical or reference checks")
    if v["objective"] == anchor["objective"]:
        plan, v = dict(risk), anchor
    return dict(**v, anchor=anchor, assignment=plan, solver="proactive_cp_sat", status="OPTIMAL")
