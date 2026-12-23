"""Exact one-period assignment for a fixed clinical admission roster.

Beds of a ward must be interchangeable. Old matched patients keep their beds.
Every initially or currently high-score patient matched by the supplied plan
must remain matched. Those are hard restrictions, including for new patients.

After reserving these places, an integral unit flow solves lex(R,D,H) without
the mismatch constraint. If it meets the bound this proves optimality. Otherwise
lex(D,R,H) supplies the other endpoint, which proves optimality when D equals
the bound and R fits. For interior points or a binding move cap we use CP-SAT.
Staying within the same ward always retains the original bed, so the ward move
objective is exact. No claim about the future trajectory follows.
"""
from __future__ import annotations

from collections import Counter

import numpy as np
from ortools.graph.python import min_cost_flow
from ortools.sat.python import cp_model

from clinical_los_policy import conditional_release
from evaluation import check_assignment
from exact import _assign_beds, _check_input


_HORIZONS = np.arange(12)  # current two-hour period and eleven future ones


def _costs(by_id, roster, prev, knots, admitted, tick, move_counts):
    burden, disruption = {}, {}
    for p in roster:
        age = tick - admitted[p] if p in prev else 0
        release = conditional_release(knots, by_id[p]["clinical_cdf"], age, _HORIZONS)
        burden[p] = round(100 * float(np.sum(1 - release)))
        count = move_counts.get(p, 0)
        if count < 0 or int(count) != count:
            raise ValueError("Movement counts must be nonnegative integers")
        disruption[p] = 10000 * (min(3, int(count)) + int(age <= 3))
    return burden, disruption


def fixed_exposure(rows, zones, prev, assignment, pressure, knots, admitted, tick, move_counts):
    """Integer tertiary cost including fixed patients, not the physical mismatch count.

    Charge expected mismatched periods truncated at 24 h, in hundredths of a
    period, multiplied by (100 + destination pressure). Each previous movement
    up to three and moving within six hours of admission each cost one extra
    unpressured mismatch period. Service age starts at actual simulated admission.
    """
    by_id = {r["pid"]: r for r in rows}
    burden, disruption = _costs(by_id, assignment, prev, knots, admitted, tick, move_counts)
    return (sum(burden[p] * (100 + pressure.get(zones[b], 0))
                for p, b in assignment.items() if zones[b] != by_id[p]["zone"])
            + sum(disruption[p] for p, b in prev.items() if assignment[p] != b))


def _flow(patients, caps, costs):
    flow = min_cost_flow.SimpleMinCostFlow()
    sink = len(patients)
    dest = {g: j for j, g in enumerate(caps, sink + 1)}
    flow.set_node_supply(sink, -len(patients))
    for g, cap in caps.items():
        flow.add_arc_with_capacity_and_unit_cost(dest[g], sink, cap, 0)
    arcs = {}
    for i, p in enumerate(patients):
        flow.set_node_supply(i, 1)
        for g in caps:
            arcs[p, g] = flow.add_arc_with_capacity_and_unit_cost(i, dest[g], 1, costs[p, g])
    status = flow.solve()
    if status != flow.OPTIMAL:
        raise RuntimeError(f"Fixed-roster flow unresolved: {status}")
    return {p: g for (p, g), arc in arcs.items() if flow.flow(arc)}


def _bounded(patients, caps, edges, costs, max_moves, max_mismatch, *, equality=False):
    model = cp_model.CpModel()
    x = {e: model.new_bool_var("") for e in edges}
    for p in patients:
        model.add_exactly_one(x[p, g] for g in caps)
    for g, cap in caps.items():
        model.add(sum(x[p, g] for p in patients) <= cap)
    for j, bound in enumerate((max_moves, max_mismatch)):
        actual = sum(x[e] for e in edges if edges[e][j])
        model.add(actual == bound if equality else actual <= bound)
    model.minimize(sum(costs[e] * x[e] for e in edges))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    status = solver.solve(model)
    if status == cp_model.INFEASIBLE:
        raise ValueError("Infeasible fixed-roster mismatch or move bound")
    if status != cp_model.OPTIMAL:
        raise RuntimeError(f"Fixed-roster assignment unresolved: {solver.status_name(status)}")
    return {p: g for (p, g), var in x.items() if solver.value(var)}


def solve_fixed_roster(rows, zones, prev, default, M, upper, pressure, knots, admitted,
                       tick, move_counts, *, risk_tie=True, exact_cost=None):
    """Optimize lexicographic moves, mismatches, exposure for exactly default's roster.

    default is a pid-to-bed map or a candidate with an assignment field. An
    infeasible tighter bound raises ValueError. With risk_tie=False no CDF or
    move history is consulted and the tertiary cost is identically zero.
    With exact_cost=(R,D), minimize exposure at those exact counts of ward
    changes and mismatches. Staying in a ward always retains the previous bed.
    """
    if isinstance(default.get("assignment"), dict):
        default = default["assignment"]
    _check_input(rows, zones, prev, M)
    check_assignment(rows, zones, prev, M, default)
    if not isinstance(upper, int) or upper < 0:
        raise ValueError("Expected a nonnegative integer mismatch bound")
    if exact_cost is not None:
        exact_cost = tuple(exact_cost)
        if (len(exact_cost) != 2 or any(not isinstance(v, int) or v < 0 for v in exact_cost)
                or exact_cost[0] > M or exact_cost[1] > upper):
            raise ValueError("Exact (R,D) must respect move and mismatch bounds")
    by_id = {r["pid"]: r for r in rows}
    old = {p: zones[b] for p, b in prev.items()}
    locked = {}
    for p, b in default.items():
        r = by_id[p]
        severe = max(r["score"], r.get("initial_score", r["score"])) >= 4
        if old.get(p) == r["zone"] or (severe and zones[b] == r["zone"]):
            locked[p] = r["zone"]
    caps = Counter(zones.values())
    caps.subtract(locked.values())
    forced_moves = sum(p in old and old[p] != g for p, g in locked.items())
    if forced_moves > M or any(c < 0 for c in caps.values()):
        raise ValueError("Infeasible matched-incumbent or severe-patient protection")
    caps = {g: caps[g] for g in sorted(caps) if caps[g]}
    patients = sorted(set(default) - locked.keys())
    if risk_tie:
        burden, disruption = _costs(by_id, default, prev, knots, admitted, tick, move_counts)
    edges = {}
    for p in patients:
        for g in caps:
            move = int(p in old and old[p] != g)
            mismatch = int(by_id[p]["zone"] != g)
            h = 0
            if risk_tie:
                h = mismatch * burden[p] * (100 + pressure.get(g, 0)) + move * disruption[p]
                if not isinstance(h, int) or h < 0:
                    raise ValueError("Expected nonnegative integer exposure costs")
            edges[p, g] = move, mismatch, h

    # One unit of either primary criterion dominates all lower-order terms.
    base = len(patients) + 1
    scale = 1 + sum(max(edges[p, g][2] for g in caps) for p in patients)
    rd = {e: (r * base + d) * scale + h for e, (r, d, h) in edges.items()}
    if sum(rd.values()) >= 1 << 60:
        raise OverflowError("Lexicographic fixed-roster objective too large")

    def totals(plan):
        return tuple(sum(edges[item][j] for item in plan.items()) for j in range(3))

    method = "fixed" if not patients else "flow_rd"
    plan = _flow(patients, caps, rd) if patients else {}
    r, d, _ = totals(plan)
    if r + forced_moves > M:
        raise ValueError("Infeasible fixed-roster move bound")
    if d > upper:
        dr = {e: (d * base + r) * scale + h for e, (r, d, h) in edges.items()}
        plan = _flow(patients, caps, dr)
        method = "flow_dr"
        r, d, _ = totals(plan)
        if d > upper:
            raise ValueError("Infeasible fixed-roster mismatch bound")
        if d < upper or r + forced_moves > M:
            plan = _bounded(patients, caps, edges, rd, M - forced_moves, upper)
            method = "bounded"
    if exact_cost is not None:
        r, d, _ = totals(plan)
        if (r + forced_moves, d) != exact_cost:
            # The lexicographic endpoint can lie outside the requested face.
            # Every locked assignment is matched, but some force a transfer.
            target_r, target_d = exact_cost
            costs = {e: edge[2] for e, edge in edges.items()}
            plan = _bounded(patients, caps, edges, costs, target_r - forced_moves,
                            target_d, equality=True)
            method = "exact_face"
    assignment = _assign_beds({**locked, **plan}, zones, prev)
    f = check_assignment(rows, zones, prev, M, assignment)
    r, d, exposure = totals(plan)
    if (assignment.keys() != default.keys() or d > upper or (f[5], f[4]) != (r + forced_moves, d)
            or (exact_cost is not None and (f[5], f[4]) != exact_cost)
            or any(zones[assignment[p]] != g for p, g in locked.items())
            or any(assignment[p] != prev[p] for p in locked if p in old and old[p] == locked[p])):
        raise AssertionError("Fixed-roster bed reconstruction disagrees with the optimum")
    if risk_tie:
        exposure += sum(disruption[p] for p in locked if p in old and old[p] != locked[p])
    return dict(assignment=assignment, R=f[5], D=f[4], exposure=exposure, solver=method)
