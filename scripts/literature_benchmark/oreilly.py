"""O'Reilly et al. (2025), Example 2 fixed actions, and a separate ICU adaptation.

Sources: https://doi.org/10.1007/s10479-025-06553-4 (sections 2, 4.2, App. A,D)
and https://arxiv.org/pdf/2406.18618 (Tables 1-2 and Algorithms 4-5).
No training or value-function approximation is performed.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import platform
from time import perf_counter

import numpy as np


CAPACITY = (12, 15, 38, 50, 99)
TYPES = ("Ortho", "Card", "Surg", "GenMed", "OthMed")
LAMBDA = (2.0252, 3.3565, 10.0159, 11.7442, 38.7853)
LOS = (5.1473, 4.1414, 3.9373, 4.5209, 2.8505)
P_ROUNDED = (0.1943, 0.2415, 0.2540, 0.2212, 0.3508)
# Entry [i,g] is the rank of ward g, not the g-th choice.
ORDER = ((1, 5, 2, 3, 4), (3, 1, 2, 4, 5), (2, 3, 1, 5, 4),
         (3, 5, 4, 1, 2), (3, 5, 4, 2, 1))
PREFERENCES = tuple(tuple(sorted(range(5), key=row.__getitem__)) for row in ORDER)
LIMITS = (0, 4, 10)
PUBLISHED = ((6.8177, 34.0887, 6.6719), (5.7643, 20.1370, 5.9918),
             (5.6983, 18.9862, 5.9408))


def oreilly_policy(rows, zones, previous, max_moves):
    """One action in the common ICU problem. Never read hidden service times.

    Only the first k waiting patients are eligible, k being vacant beds.
    Process all patients by common priority. A new patient may displace an
    incumbent with strictly lower order. The displaced incumbent remains
    admitted, and receives a vacant bed at its priority turn. No move chains.
    """
    def key(r):
        return -r["W"], r["arrival"], r["rank"], r["pid"]

    ranked = sorted(rows, key=key)
    priority = {r["pid"]: i for i, r in enumerate(ranked)}
    if (len(priority) != len(rows) or not previous.keys() <= priority.keys()
            or not set(previous.values()) <= zones.keys()
            or len(set(previous.values())) != len(previous) or max_moves < 0):
        raise ValueError("Invalid ICU state")
    by_zone = {}
    for b, g in sorted(zones.items()):
        by_zone.setdefault(g, []).append(b)
    ward_order = sorted(by_zone)
    available = len(zones) - len(previous)
    new = [r["pid"] for r in ranked if r["pid"] not in previous][:available]
    admitted = set(new)
    result = dict(previous)
    occupant = {b: p for p, b in previous.items()}
    moves = 0
    for r in ranked:
        p = r["pid"]
        if p in result or (p not in previous and p not in admitted):
            continue
        for g in sorted(ward_order, key=lambda z: z != r["zone"]):
            bed = next((b for b in by_zone[g] if b not in occupant), None)
            if bed is None and p in admitted and moves < max_moves:
                # Only unprocessed incumbents can have lower priority.
                victim = max((occupant[b] for b in by_zone[g]), key=priority.get)
                if priority[victim] > priority[p]:
                    bed = result.pop(victim)
                    moves += 1
            if bed is not None:
                occupant[bed] = p
                result[p] = bed
                break
        else:
            raise RuntimeError("No bed for an admitted patient")
    if (result.keys() != previous.keys() | admitted
            or len(set(result.values())) != len(result)
            or sum(result[p] != b for p, b in previous.items()) != moves
            or moves > max_moves):
        raise RuntimeError("ICU assignment failed validation")
    return result


def allocate_counts(n, queue, limit):
    """Vectorized fixed action. n[replicate,ward,type] is updated in place."""
    free = np.asarray(CAPACITY) - n.sum(axis=2)
    left = np.full(len(n), limit, dtype=np.int64)
    pending = np.zeros_like(queue)
    for i, order in enumerate(PREFERENCES):
        # Lines 7-13. An origin with a deferred move is already full again.
        # All off-diagonal transfer costs are equal. With the same destination
        # ranking for each origin, deferred transfers can be grouped by type.
        if limit and i:
            waiting = pending[:, i]
            for g in order:
                x = np.minimum(waiting, free[:, g])
                free[:, g] -= x
                n[:, g, i] += x
                waiting -= x
        waiting = queue[:, i].copy()
        for g in order:
            x = np.minimum(waiting, free[:, g])
            free[:, g] -= x
            n[:, g, i] += x
            waiting -= x
            if limit and i < 4:
                # Lines 21-26. Remove the displaced type at source immediately.
                # This preserves n and the pending list as disjoint partitions.
                possible = np.minimum(waiting, left)
                if possible.any():
                    for j in range(4, i, -1):
                        y = np.minimum(possible, n[:, g, j])
                        pending[:, j] += y
                        n[:, g, j] -= y
                        n[:, g, i] += y
                        possible -= y
                        left -= y
                        waiting -= y
            if not waiting.any():
                break
        if waiting.any():
            raise RuntimeError("Admissions exceed available capacity")
    if pending.any():
        raise RuntimeError("Unassigned transfers")
    return n, limit - left


def _checks():
    # Table 1 capacities supersede inconsistent example occupancy in the prose.
    # Fill Ortho with 8 Ortho and 4 Card. Seven Ortho and three Card arrive.
    initial = np.zeros((1, 5, 5), dtype=np.int64)
    initial[0, 0, :2] = [8, 4]
    q = np.array([[7, 3, 0, 0, 0]])
    checks = []
    for limit in (0, 1, 4, 10):
        n, moved = allocate_counts(initial.copy(), q, limit)
        m = min(limit, 4)
        expected = np.zeros_like(n)
        expected[0, 0, :2] = [8+m, 4-m]
        expected[0, 2, 0] = 7-m
        expected[0, 1, 1] = 3+m
        if not np.array_equal(n, expected) or moved[0] != m:
            raise RuntimeError("Ward displacement microcase failed")
        checks.append(dict(limit=limit, transfers=m, post=n[0].tolist()))
    return dict(initial=initial[0].tolist(), accepted=q[0].tolist(), results=checks)


def _summarize(values, reference=None):
    mean = float(values.mean())
    se = float(values.std(ddof=1)) / math.sqrt(len(values))
    result = dict(mean=mean, simulation_se=se, normal_95_ci=[mean-1.96*se, mean+1.96*se])
    if reference is not None:
        result.update(published=reference, difference=mean-reference,
                      relative_difference_percent=100*(mean-reference)/reference)
    return result


def simulate(repeats=1000, days=1825, seed=20261221, warmup=0, rounded=False):
    """Independent simulated hospitals within each policy, shared arrival prefixes.

    Draw a Poisson total. For capacities b1<=b2<=b3 sample the accepted types
    for the first min(b1,Q) arrivals, then the extra arrivals up to b2 and b3.
    This is exactly a common iid sequence of type labels, stopped by capacity.
    """
    if repeats < 2 or days <= 0 or warmup < 0:
        raise ValueError("Need at least two replications and a positive duration")
    started = perf_counter()
    micro = _checks()
    root = np.random.SeedSequence(seed)
    totals, labels, *departure_rng = [np.random.default_rng(x) for x in root.spawn(5)]
    multipliers = np.where(np.eye(5, dtype=bool), 1., 0.8)
    departure = (multipliers * np.asarray(P_ROUNDED) if rounded
                 else multipliers / np.asarray(LOS))
    mix = np.asarray(LAMBDA) / sum(LAMBDA)
    n = np.zeros((3, repeats, 5, 5), dtype=np.int64)
    stats = np.zeros((3, repeats, 5), dtype=np.int64)
    idx = np.arange(repeats)
    for day in range(warmup + days):
        offered = totals.poisson(sum(LAMBDA), size=repeats)
        free = sum(CAPACITY) - n.sum(axis=(2, 3))
        accepted = np.minimum(offered, free)
        order = np.argsort(accepted, axis=0)
        prefix = np.zeros((repeats, 5), dtype=np.int64)
        queues = np.empty((3, repeats, 5), dtype=np.int64)
        prev = 0
        for policy in order:
            count = accepted[policy, idx]
            prefix += labels.multinomial(count-prev, mix)
            queues[policy, idx] = prefix
            prev = count
        for a, limit in enumerate(LIMITS):
            before = n[a].sum(axis=1)
            state, moved = allocate_counts(n[a], queues[a], limit)
            if ((state < 0).any() or (state.sum(axis=2) > CAPACITY).any()
                    or not np.array_equal(state.sum(axis=1), before + queues[a])
                    or not np.array_equal(queues[a].sum(axis=1), accepted[a])
                    or (moved > limit).any() or (moved < 0).any()):
                raise RuntimeError(f"Invalid action on day {day}, limit {limit}")
            occupied = state.sum(axis=(1, 2))
            nonprimary = occupied - state.trace(axis1=1, axis2=2)
            if day >= warmup:
                stats[a] += np.column_stack((nonprimary, offered-accepted[a], moved,
                                             accepted[a], occupied))
            state -= departure_rng[a].binomial(state, departure)
    results = []
    for a, limit in enumerate(LIMITS):
        nonprimary, redirected, transfers, admitted, occupied = stats[a].T / days
        cost = (2*stats[a, :, 0] + 11*stats[a, :, 2]) / (10*days)
        ref = PUBLISHED[a]
        results.append(dict(action=a+1, max_transfers=limit,
                            cost=_summarize(cost, ref[0]),
                            nonprimary=_summarize(nonprimary, ref[1]),
                            redirected=_summarize(redirected, ref[2]),
                            transfers=_summarize(transfers),
                            admitted=_summarize(admitted), occupied=_summarize(occupied),
                            replicate_totals=stats[a].tolist()))
    return dict(
        model="Original-scale Example 2, fixed actions only, Algorithms 4 and 5",
        sources=["https://doi.org/10.1007/s10479-025-06553-4",
                 "https://arxiv.org/pdf/2406.18618#page=15",
                 "https://arxiv.org/pdf/2406.18618#page=28"],
        table="Table 1 inputs and Table 2 means per day. No ADP or policy iteration.",
        seed=seed, rng="SeedSequence.spawn(5), PCG64: offered, types, departures a=1/2/3",
        numpy=np.__version__, python=platform.python_version(), repeats=repeats,
        days=days, warmup_days=warmup, initial_state="empty", types=TYPES,
        primary_departure_source="Table 1 rounded p" if rounded else "1 / Table 1 mean LOS",
        arrival_rates=LAMBDA, capacities=CAPACITY, ward_rank_matrix=ORDER,
        mean_primary_los_days=LOS, departure_probabilities_by_ward_type=departure.tolist(),
        daily_cost="0.2 * post-decision nonprimary + 1.1 * transfers; no admission cost",
        assumptions=[
            "Arrival count capped at beds available per equations 13-14. Excess redirected.",
            "Independent binomial departures after allocation. Primary probability "
            "multiplied by 0.8 in nonprimary wards (Appendix D).",
            "Original seed, initialization, warm-up and exact unrounded parameters unknown. "
            "The numerical target is a published simulated mean, not a ground truth constant.",
            "Equal transfer costs favor the patient's best available ward. Algorithm 5 "
            "line 26 is interpreted as removing the displaced patient from the source once.",
            "The illustrative Ortho occupancy in section 4.2 conflicts with Table 1. "
            "The microcase uses 8 + 4 = 12 in that ward to respect the published capacity.",
            "Intervals quantify Monte Carlo error across replicate means only. "
            "Departures are independent across policies. Arrival order is shared."
        ],
        microcase=micro, checked_policy_days=3*repeats*(days+warmup),
        checks="After every action: capacity, nonnegativity, conservation by type, "
               "accepted count, transfer budget and all displaced patients placed.",
        replicate_total_fields=["nonprimary", "redirected", "transfers", "admitted", "occupied"],
        results=results, wall_seconds=perf_counter()-started)


def sensitivity_checks(args):
    """Change one simulation assumption at a time. Never replace the initial run."""
    cases = {}
    for label, warmup, rounded in (("extra_90_day_warmup", args.warmup + 90, False),
                                  ("table_rounded_probability", args.warmup, True)):
        alt = simulate(args.repeats, args.days, args.seed, warmup, rounded)
        for item in alt["results"]:
            item.pop("replicate_totals")
        alt.pop("replicate_total_fields")
        cases[label] = alt
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=1000)
    parser.add_argument("--days", type=int, default=1825)
    parser.add_argument("--warmup", type=int, default=0)
    parser.add_argument("--seed", type=int, default=20261221)
    parser.add_argument("--skip-sensitivity", action="store_true")
    args = parser.parse_args()
    result = simulate(args.repeats, args.days, args.seed, args.warmup)
    if not args.skip_sensitivity:
        result["exploratory_sensitivity"] = sensitivity_checks(args)
        result["sensitivity_note"] = (
            "Post-hoc single-factor checks of initialization and rounding after observing "
            "lower costs than Table 2. Neither identifies the original initialization.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False),
                           encoding="utf-8")
    for item in result["results"]:
        print("action", item["action"], {k: round(item[k]["mean"], 5)
              for k in ("cost", "nonprimary", "redirected", "transfers")})
    print("elapsed", round(result["wall_seconds"], 3))


if __name__ == "__main__":
    main()
