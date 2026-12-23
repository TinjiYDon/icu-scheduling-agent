"""The ICU-only research model used by all case-comparison methods.

The input is a decision snapshot, not a real admission queue. Beds are
interchangeable within a zone: there are no individual-bed prohibitions,
isolation eligibility constraints, ventilator constraints or ward admissions.
Old patients must remain in ICU. A retained patient's original bed is kept
whenever its assigned zone is unchanged. See docs/ICU_RESEARCH_MODEL.md.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from time import perf_counter

from ortools.sat.python import cp_model


OBJECTIVES = ("icu_count", "priority_served", "severe_ward", "zone_load_range",
              "zone_mismatch", "bed_moves")
SOLVER_SEED = 0
MAX_TIME_SECONDS = 10.0


def _check_input(rows, zones, previous, max_moves):
    ids = [r["pid"] for r in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("Repeated patient identifier")
    if any(not isinstance(b, int) or not isinstance(z, str) for b, z in zones.items()):
        raise ValueError("Beds must have integer identifiers and string zones")
    if set(previous) - set(ids) or set(previous.values()) - set(zones):
        raise ValueError("Unknown incumbent or unavailable incumbent bed")
    if len(set(previous.values())) != len(previous):
        raise ValueError("Duplicate original bed")
    if not isinstance(max_moves, int) or max_moves < 0:
        raise ValueError("Invalid move budget")
    for r in rows:
        s = r["score"]
        if not isinstance(s, int) or not 0 <= s <= 12 or r["W"] != 1000 + 100 * s:
            raise ValueError("Expected complete three-component score and W=1000+100*s")
        if not isinstance(r["zone"], str) or not r["zone"]:
            raise ValueError("Expected a declared preferred zone")


def evaluate(rows, zones, assignment, previous=None):
    """Return the common six-column evaluation, with f2=0 by definition."""
    previous = previous or {}
    by_id = {r["pid"]: r for r in rows}
    loads = Counter({zone: 0 for zone in zones.values()})
    loads.update(zones[b] for b in assignment.values())
    load_range = max(loads.values()) - min(loads.values()) if loads else 0
    return [len(assignment), sum(by_id[p]["W"] for p in assignment), 0, load_range,
            sum(by_id[p]["zone"] != zones[b] for p, b in assignment.items()),
            sum(p in assignment and assignment[p] != b for p, b in previous.items())]


def validate(rows, zones, solution, previous=None, max_moves=0):
    previous = previous or {}
    _check_input(rows, zones, previous, max_moves)
    ids = {r["pid"] for r in rows}
    assigned = solution["assignment"]
    if set(assigned) - ids or set(assigned.values()) - set(zones):
        raise ValueError("Unknown assignment patient or bed")
    if len(set(assigned.values())) != len(assigned):
        raise ValueError("A bed is assigned more than once")
    if not set(previous) <= set(assigned):
        raise ValueError("Incumbent returned to waiting")
    actual = evaluate(rows, zones, assigned, previous)
    if actual != solution["f"] or actual[0] != min(len(rows), len(zones)):
        raise ValueError("Objective or maximal occupancy mismatch")
    if actual[5] > max_moves:
        raise ValueError("Move budget exceeded")
    if solution["waiting"] != sorted(ids - set(assigned)):
        raise ValueError("Waiting partition mismatch")


def _assign_beds(selected_zones, zones, previous):
    """Lift a zone allocation to exact beds while retaining every possible old bed."""
    assignment = {p: b for p, b in previous.items() if selected_zones[p] == zones[b]}
    free = defaultdict(list)
    for bed, zone in sorted(zones.items()):
        if bed not in assignment.values():
            free[zone].append(bed)
    for p, zone in sorted(selected_zones.items()):
        if p not in assignment:
            assignment[p] = free[zone].pop(0)
    return dict(sorted(assignment.items()))


def _build(rows, zones, previous, max_moves):
    capacities = Counter(zones.values())
    model = cp_model.CpModel()
    y = {(r["pid"], g): model.new_bool_var(f"y_{r['pid']}_{g}")
         for r in rows for g in sorted(capacities)}
    for r in rows:
        p = r["pid"]
        admission = sum(y[p, g] for g in capacities)
        model.add(admission == 1 if p in previous else admission <= 1)
        if p in previous and max_moves == 0:
            model.add(y[p, zones[previous[p]]] == 1)
    for g, capacity in capacities.items():
        model.add(sum(y[r["pid"], g] for r in rows) <= capacity)
    model.add(sum(y.values()) == min(len(rows), len(zones)))
    f1 = sum(r["W"] * y[r["pid"], g] for r in rows for g in capacities)
    f4 = sum(y[r["pid"], g] for r in rows for g in capacities if g != r["zone"])
    f5 = sum(1 - y[p, zones[b]] for p, b in previous.items())
    model.add(f5 <= max_moves)
    return model, y, (f1, f4, f5)


def _solve(rows, zones, previous, max_moves, epsilon=None, costs=None):
    started = perf_counter()
    model, y, (f1, f4, f5) = _build(rows, zones, previous, max_moves)
    stages = [("f1", f1, "max"), ("f4", f4, "min"), ("f5", f5, "min")]
    if epsilon is not None:
        model.add(f4 <= epsilon[0])
        model.add(f5 <= epsilon[1])
    if costs is not None:
        objective = f1 - costs[0] * f4 - costs[1] * f5
        stages.insert(0, ("weighted", objective, "max"))

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = SOLVER_SEED
    solver.parameters.max_time_in_seconds = MAX_TIME_SECONDS
    trace = []
    for name, expr, sense in stages:
        model.maximize(expr) if sense == "max" else model.minimize(expr)
        status = solver.solve(model)
        status_name = solver.status_name(status)
        record = {"objective": name, "status": status_name, "seconds": solver.wall_time}
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            record.update(value=solver.value(expr), bound=solver.best_objective_bound)
        trace.append(record)
        if status != cp_model.OPTIMAL:
            if status == cp_model.INFEASIBLE and len(trace) != 1:
                raise RuntimeError("A previously proved optimum became infeasible")
            return {"status": status_name, "epsilon": epsilon, "stages": trace,
                    "runtime_seconds": perf_counter() - started}
        model.add(expr == solver.value(expr))

    selected_zones = {p: g for (p, g), var in y.items() if solver.value(var)}
    assignment = _assign_beds(selected_zones, zones, previous)
    result = {"status": "OPTIMAL", "epsilon": epsilon, "stages": trace,
              "assignment": assignment, "waiting": sorted({r["pid"] for r in rows} - set(assignment)),
              "f": evaluate(rows, zones, assignment, previous),
              "runtime_seconds": perf_counter() - started}
    validate(rows, zones, result, previous, max_moves)
    if [result["f"][i] for i in (1, 4, 5)] != [solver.value(expr) for expr in (f1, f4, f5)]:
        raise RuntimeError("Zone solution and exact-bed reconstruction disagree")
    if epsilon is not None and (result["f"][4] > epsilon[0] or result["f"][5] > epsilon[1]):
        raise RuntimeError("Epsilon bound violated")
    return result


def _key(solution):
    f = solution["f"]
    return (-f[1], f[4], f[5])


def solve_front(rows, zones, previous=None, max_moves=0):
    """Enumerate the full integer epsilon grid under one maximal-occupancy guard.

    Completeness applies to objective vectors in this snapshot, not every
    equivalent bed permutation or a multi-period trajectory optimum.
    """
    started = perf_counter()
    previous = dict(previous or {})
    rows = sorted(rows, key=lambda r: r["pid"])
    _check_input(rows, zones, previous, max_moves)
    grid = []
    unique = {}
    # Enumerate from tight to relaxed; the grid is finite and every cell is checked.
    for e5 in range(min(max_moves, len(previous)) + 1):
        for e4 in range(len(zones) + 1):
            solution = _solve(rows, zones, previous, max_moves, epsilon=(e4, e5))
            grid.append(solution)
            if solution["status"] == "OPTIMAL":
                unique.setdefault(_key(solution), solution)
    incomplete = [s for s in grid if s["status"] not in ("OPTIMAL", "INFEASIBLE")]
    front = [unique[k] for k in sorted(unique) if not any(
        v != k and all(a <= b for a, b in zip(v, k)) for v in unique)]
    if not front or incomplete:
        raise RuntimeError(f"Unproved epsilon grid: {len(incomplete)} incomplete cells, {len(front)} front points")
    return {"front": front, "grid": grid, "selected": min(front, key=_key),
            "complete": True, "max_moves": max_moves,
            "occupancy_floor": min(len(rows), len(zones)),
            "grid_status_counts": dict(Counter(s["status"] for s in grid)),
            "runtime_seconds": perf_counter() - started}


def solve_weighted(rows, zones, previous=None, max_moves=0, mismatch_cost=100, move_cost=100):
    """Fixed exchange rate: a mismatch/move costs 100 integer priority units."""
    previous = dict(previous or {})
    rows = sorted(rows, key=lambda r: r["pid"])
    _check_input(rows, zones, previous, max_moves)
    if any(not isinstance(v, int) or v < 0 for v in (mismatch_cost, move_cost)):
        raise ValueError("Expected nonnegative integer penalties")
    result = _solve(rows, zones, previous, max_moves, costs=(mismatch_cost, move_cost))
    if result["status"] != "OPTIMAL":
        raise RuntimeError(f"Weighted solution not proved: {result['status']}")
    result["costs"] = {"mismatch": mismatch_cost, "move": move_cost}
    result["weighted_value"] = result["f"][1] - mismatch_cost * result["f"][4] - move_cost * result["f"][5]
    return result
