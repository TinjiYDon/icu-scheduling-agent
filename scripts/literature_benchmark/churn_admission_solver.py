"""Bounded ordinary-admission alternative to the clinical roster.

Fix the incumbent and severe membership, the number of new admissions and the
matched protections. A unit of movement dominates every feasible combination
of mismatch, raw score loss and integer clinical cost, in that order. Exposure
is reported separately. Only proved optimal solutions are used for comparisons.
"""
from collections import Counter
from numbers import Integral

from ortools.sat.python import cp_model

from churn_roster_solver import fixed_exposure, solve_fixed_roster
from evaluation import check_assignment
from exact import _assign_beds, _check_input
from stability_model import priority_cutoff


def solve_near_roster(rows, zones, prev, default, M, upper, pressure, knots, admitted,
                      tick, move_counts, *, epsilon, loss_cap, cutoff):
    """Minimize lex(R,D,loss,cost) subject to the supplied clinical cost slack.

    The loss cap and ordinary cutoff come from the same-state strict audit.
    The age rule compares a rejected ordinary patient to every newcomer,
    including a mandatory severe admission. Costs may be negative.
    """
    _check_input(rows, zones, prev, M)
    base = check_assignment(rows, zones, prev, M, default)
    if any(not isinstance(x, Integral) or x < 0 for x in (epsilon, loss_cap, upper)):
        raise ValueError("Invalid admission bounds")
    if base[4] > upper:
        raise ValueError("Default plan exceeds the supplied mismatch bound")
    k, _, _, best = priority_cutoff(rows, zones, prev)
    by_id = {r["pid"]: r for r in rows}
    score = {p: r["score"] for p, r in by_id.items()}
    severe = {p for p, r in by_id.items() if max(score[p], r.get("initial_score", score[p])) >= 4}
    old = {p: zones[b] for p, b in prev.items()}
    pending = by_id.keys() - prev.keys()
    ordinary = pending - severe
    baseline = default.keys() - prev.keys()
    high = baseline & severe
    count = k - len(high)
    aged = {p for p in ordinary if by_id[p].get("wait_steps", 0) >= 6}
    prices = {p: by_id[p]["waiting_cost"] for p in pending}
    if any(not isinstance(c, Integral) for c in prices.values()):
        raise ValueError("Expected integer clinical admission costs")
    prices = {p: int(c) for p, c in prices.items()}
    ceiling = sum(prices[p] for p in baseline) + epsilon
    protected = {p for p, b in default.items() if p in severe and zones[b] == by_id[p]["zone"]}
    matched = {p for p, g in old.items() if g == by_id[p]["zone"]}

    def result(plan, method, status="OPTIMAL"):
        f = check_assignment(rows, zones, prev, M, plan)
        new = plan.keys() - prev.keys()
        cost = sum(prices[p] for p in new)
        loss = (best - f[1]) // 100
        lowest = min((score[p] for p in new), default=13)
        if (new & severe != high or len(new & ordinary) != count
                or any(plan[p] != prev[p] for p in matched)
                or any(zones[plan[p]] != by_id[p]["zone"] for p in protected)
                or any(score[p] > lowest for p in aged - new)
                or any(score[p] < cutoff - 1 for p in new & ordinary)
                or not 0 <= loss <= loss_cap or cost > ceiling or f[4] > upper or f[5] > base[5]):
            raise AssertionError("Ordinary-admission alternative violated its bounds")
        h = fixed_exposure(rows, zones, prev, plan, pressure, knots, admitted, tick, move_counts)
        return dict(assignment=plan, R=f[5], D=f[4], waiting_cost=cost, loss=loss,
                    solver=method, status=status, exposure=h)

    if not count or not ordinary - baseline:
        fixed = solve_fixed_roster(rows, zones, prev, default, M, upper, pressure,
                                    knots, admitted, tick, move_counts)
        return result(fixed["assignment"], "fixed_" + fixed["solver"])

    # Subtracting the strict ordinary cutoff from every ordinary score gives
    # nonnegative contributions from omitted higher and selected lower scores.
    # Each accepted ordinary is therefore at least cutoff-loss_cap and cutoff-1.
    possible = {p for p in ordinary if score[p] >= cutoff - min(1, loss_cap)}
    if not baseline - high <= possible:
        raise ValueError("Default admission contradicts the supplied strict cutoff")
    required = set(prev) | high | {p for p in possible if score[p] > cutoff + loss_cap}
    locked = {p: by_id[p]["zone"] for p in matched | protected}
    if not base[5]:
        locked.update(old)
    caps = Counter(zones.values())
    caps.subtract(locked.values())
    wards = sorted(g for g, capacity in caps.items() if capacity)
    model = cp_model.CpModel()
    patients = sorted((required | possible) - locked.keys())
    x = {(p, g): model.new_bool_var("") for p in patients for g in wards}
    selected = {p: 1 for p in locked}
    for p in patients:
        taken = sum(x[p, g] for g in wards)
        if p in required:
            model.add(taken == 1)
            selected[p] = 1
        else:
            selected[p] = model.new_bool_var("")
            model.add(taken == selected[p])
    for g in wards:
        model.add(sum(x[p, g] for p in patients) <= caps[g])
    model.add(sum(selected[p] for p in sorted(possible)) == count)
    # For each score, accepting anyone below it forces every aged applicant
    # at that score. Excluded low scores are represented by constant zeros.
    admissible = sorted(possible | high)
    for s in sorted({score[p] for p in aged}):
        lower = sum(selected[p] for p in admissible if score[p] < s)
        for p in sorted(aged):
            if score[p] == s:
                model.add(lower <= k * selected.get(p, 0))
    r = sum(p in old and old[p] != g for p, g in locked.items())
    r += sum(var for (p, g), var in x.items() if p in old and old[p] != g)
    d = sum(by_id[p]["zone"] != g for p, g in locked.items())
    d += sum(var for (p, g), var in x.items() if by_id[p]["zone"] != g)
    strict_raw = (best - 1000 * len(default)) // 100
    loss = strict_raw - sum(score[p] * selected[p] for p in sorted(selected))
    cost = sum(prices[p] * selected[p] for p in admissible)
    model.add(r <= base[5])
    model.add(d <= upper)
    model.add(loss >= 0)
    model.add(loss <= loss_cap)
    model.add(cost <= ceiling)
    # Fixed severe costs cancel. Even when costs are negative, changing all
    # ordinary selections cannot span a range as large as this radix.
    scale = 1 + count * (max(prices[p] for p in possible) - min(prices[p] for p in possible))
    model.minimize(((r * (upper + 1) + d) * (loss_cap + 1) + loss) * scale + cost)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    status = solver.solve(model)
    if status != cp_model.OPTIMAL:
        raise RuntimeError(f"Ordinary-admission optimum unresolved: {solver.status_name(status)}")
    chosen = {**locked, **{p: g for (p, g), var in x.items() if solver.value(var)}}
    out = result(_assign_beds(chosen, zones, prev), "bounded_admission")
    if tuple(out[key] for key in ("R", "D", "loss", "waiting_cost")) != tuple(
            solver.value(expr) for expr in (r, d, loss, cost)):
        raise AssertionError("Lifted admission objectives differ from the optimum")
    return out
