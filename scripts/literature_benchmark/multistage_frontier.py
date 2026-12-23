"""Efficient statewise (R,D) points with sampled assignment representatives.

The first assignment is exactly the frozen pressure_queue policy. Each
additional point is certified by the grouped exact solver with a tighter
mismatch bound. Given a point, an auxiliary flow samples alternative cutoff
admissions, mover identities and destination zones. This does not enumerate
all successor states or certify downstream optimality. Assumes homogeneous
beds in each ward and no patient-specific assignment restrictions.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from random import Random

from ortools.graph.python import min_cost_flow

from evaluation import check_assignment
from exact import _assign_beds
from pressure_exact import GuardedPolicy, PressureGuardedPolicy
from stability_model import GuardConfig, priority_cutoff


_CONFIG = GuardConfig(regret_bp=100, instant_cap_bp=250)


def _variants(by_id, zones, prev, required, eligible, k, base, count, rng):
    """Reassign movers and eligible newcomers, holding the other beds fixed.

    Swapping mover identities within (old zone, preference) preserves R,D.
    With that choice fixed, a min-D flow on the residual capacities must
    attain the certified D. Any improvement would dominate the anchor.
    No mover can return to their home zone at that D for the same reason.
    The tertiary costs only sample alternatives within this optimal face.
    """
    if not count:
        return
    plan = base["assignment"]
    old = {p: zones[b] for p, b in prev.items()}
    dest = {p: zones[b] for p, b in plan.items()}
    classes = defaultdict(list)
    moved = Counter()
    for p in sorted(prev):
        key = old[p], by_id[p]["zone"]
        classes[key].append(p)
        moved[key] += int(dest[p] != old[p])
    if k == 0 and not base["R"]:
        return
    if base["D"] == 0 and len(eligible) == k:
        return  # Everyone's identity and destination are forced.
    opportunities = sorted(eligible)
    # Minimize forecast duration, favor longer waits, then use random
    # diversity. No realized LOS, future scores or arrivals enter the flow.
    def duration(p):
        r = by_id[p]
        return r.get("lookahead_duration", r.get("predicted_release", r["remaining_est_steps"]))

    used = Counter(dest.items())
    for index in range(count):
        movers = set()
        for key, patients in classes.items():
            number = moved[key]
            if number:
                movers.update(rng.sample(patients, number))
        fixed = {p: g for p, g in old.items() if p not in movers}
        caps = Counter(zones.values())
        caps.subtract(fixed.values())
        wards = sorted(g for g, cap in caps.items() if cap)
        patients = sorted(movers) + opportunities
        n = k + len(movers)
        if index == 0:
            order = sorted({duration(p) for p in opportunities})
            ranks = {t: j for j, t in enumerate(order)}
            priority = {p: ranks[duration(p)] for p in opportunities}
        elif index == 1:
            waits = {p: by_id[p].get("wait_steps", 0) for p in opportunities}
            ranks = {t: j for j, t in enumerate(sorted(set(waits.values()), reverse=True))}
            priority = {p: ranks[t] for p, t in waits.items()}
        else:
            priority = {}
        # Among equal admission ranks avoid reusing earlier assignment
        # edges. Seeded noise breaks residual ties. A unit of D outweighs
        # all possible rank and diversity costs on the n flow paths.
        noise = 31
        rank_scale = n * ((index + 2) * noise - 1) + 1
        d_scale = (n * max(priority.values(), default=0) + 1) * rank_scale
        flow = min_cost_flow.SimpleMinCostFlow()
        tie, sink = len(patients), len(patients)+1
        ward_id = {g: i for i, g in enumerate(wards, sink+1)}
        flow.set_node_supply(tie, k-len(required))
        flow.set_node_supply(sink, -n)
        for g in wards:
            flow.add_arc_with_capacity_and_unit_cost(ward_id[g], sink, caps[g], 0)
        arcs = {}
        for i, p in enumerate(patients):
            if p in required or p in movers:
                flow.set_node_supply(i, 1)
            else:
                flow.add_arc_with_capacity_and_unit_cost(tie, i, 1, 0)
            for g in wards:
                if old.get(p) == g:
                    continue
                cost = (int(by_id[p]["zone"] != g) * d_scale + priority.get(p, 0) * rank_scale
                        + used[p, g]*noise + rng.randrange(noise))
                arcs[p, g] = flow.add_arc_with_capacity_and_unit_cost(i, ward_id[g], 1, cost)
        status = flow.solve()
        if status != flow.OPTIMAL:
            raise RuntimeError(f"Unable to certify alternative admission flow: {status}")
        selected = {**fixed, **{p: g for (p, g), arc in arcs.items() if flow.flow(arc)}}
        used.update(selected.items())
        yield _assign_beds(selected, zones, prev)


def generate_candidates(rows, zones, prev, M, pressure, occupied, regret, *, seed=0, variants=3):
    """Return (actions, guard) for the pre-decision observed snapshot.

    occupied and regret are totals *before* this decision. Only commit the
    chosen action's regret. variants bounds extra flows per efficient point.
    Actions begin with one representative per point in increasing R order.
    """
    if any(not isinstance(x, int) or x < 0 for x in (occupied, regret, variants)):
        raise ValueError("Expected nonnegative integer history and variant count")
    if regret > occupied // 100:
        raise ValueError("Regret already exceeds the incoming budget")
    reference = PressureGuardedPolicy(_CONFIG, pressure, "pressure_queue")
    reference.total_occupied, reference.total_regret = occupied, regret
    assignment = reference(rows, zones, prev, M)
    audit = reference.last_audit
    guard = {k: v for k, v in audit.items() if k not in ("regret", "cumulative_regret", "forecast_cost")}
    guard["n"] = min(len(rows), len(zones))
    dstar = guard["minimum_mismatch"]
    by_id = {r["pid"]: r for r in rows}
    candidates = []
    seen = set()

    def record(plan, r_target, d_target, path):
        key = tuple(sorted(plan.items()))
        if key in seen:
            return
        f = check_assignment(rows, zones, prev, M, plan)
        if (f[1], f[5], f[4]) != (guard["priority_optimum"], r_target, d_target):
            raise AssertionError("Incorrect priority or uncertified frontier point")
        e = f[4] - dstar
        if not 0 <= e <= guard["allowance"] or regret + e > guard["cumulative_limit"]:
            raise AssertionError("Frontier action exceeds budget")
        h = sum(max(1, by_id[p]["remaining_est_steps"]) * (100 + pressure.get(zones[b], 0))
                for p, b in plan.items() if by_id[p]["zone"] != zones[b])
        candidates.append(dict(assignment=plan, R=f[5], D=f[4], H=h, regret=e, path=path))
        seen.add(key)

    # lex(R,D,H) returns the left endpoint of the current r(e) plateau.
    # Jumping to e-1 below that endpoint skips only dominated points.
    solver = reference
    while True:
        e = solver.last_audit["regret"]
        moves = sum(assignment[p] != b for p, b in prev.items())
        if candidates and not (e < candidates[-1]["regret"] and moves > candidates[-1]["R"]):
            raise AssertionError("Expected strict frontier progression")
        record(assignment, moves, dstar + e, solver.last_stats["path"])
        if e == 0:
            break
        solver = GuardedPolicy(GuardConfig(static_allowance=e-1), pressure)
        assignment = solver(rows, zones, prev, M)
    bases = candidates.copy()
    guard["frontier"] = [dict(R=a["R"], D=a["D"], regret=a["regret"]) for a in bases]
    rng = Random(seed)
    k, required, eligible, _ = priority_cutoff(rows, zones, prev)
    for base in bases:
        for plan in _variants(by_id, zones, prev, required, eligible, k, base, variants, rng):
            record(plan, base["R"], base["D"], "alternative_flow")
    return candidates, guard
