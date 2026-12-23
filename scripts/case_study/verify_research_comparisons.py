"""Independent ICU-only audit using the standard library and anonymous inputs.

No optimizer or model helpers are imported. The static oracle selects patients
by preferred-zone counts. For the small rolling snapshots the oracle enumerates
assignments to actual beds, including moves within a zone.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections import Counter, defaultdict
from itertools import accumulate, combinations, permutations
from math import comb, perm
from pathlib import Path


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _front(vectors):
    return {v for v in vectors if not any(
        u != v and u[0] >= v[0] and u[1] <= v[1] and u[2] <= v[2]
        for u in vectors
    )}


def _mismatch(row, zone):
    return int(bool(row["zone"]) and row["zone"] != zone)


def _admit(rows, capacities):
    """Find maximum W for each count and its minimum possible mismatch.

    Within each preference group, choosing the k heaviest always suffices.
    Up to capacity[g] of these k can be matched independently for every g.
    The remaining slots can absorb all overflow and unknown preferences
    because all beds are feasible. Unknown preferences incur no mismatch.
    """
    groups = defaultdict(list)
    for row in rows:
        groups[row["zone"]].append(row["W"])
    target = min(len(rows), sum(capacities.values()))
    dp = {(0, 0): 0}
    for zone, weights in groups.items():
        totals = list(accumulate(sorted(weights, reverse=True), initial=0))
        nxt = {}
        for (n, misses), weight in dp.items():
            for k in range(min(len(weights), target - n) + 1):
                penalty = max(0, k - capacities[zone]) if zone else 0
                key = n + k, misses + penalty
                value = weight + totals[k]
                if key not in nxt or value > nxt[key]:
                    nxt[key] = value
        dp = nxt
    return {(w, d) for (n, d), w in dp.items() if n == target}


def _oracle(rows, zones, previous, max_moves):
    records = {row["pid"]: row for row in rows}
    _check(len(records) == len(rows), "duplicate patient")
    zones = {str(b): z for b, z in zones.items()}
    old = {p: str(b) for p, b in previous.items()}
    _check(old.keys() <= records.keys(), "incumbent absent from current state")
    _check(len(set(old.values())) == len(old) and set(old.values()) <= zones.keys(),
           "invalid incumbent beds")
    _check(isinstance(max_moves, int) and 0 <= max_moves <= 2, "expected M=0,1,2")
    if not old:
        vectors = {(w, d, 0) for w, d in _admit(rows, Counter(zones.values()))}
        return _front(vectors), {"algorithm": "preference_group_dp"}

    vacant = zones.keys() - set(old.values())
    waiting = [r for r in rows if r["pid"] not in old]
    remaining = min(len(vacant), len(waiting))
    incumbent_w = sum(records[p]["W"] for p in old)
    vectors, cache = set(), {}
    count = 0
    limit = min(max_moves, len(old))
    # For the reference states this upper bound is below 120,000. Use a
    # DP for new admissions when many empty beds make permutations expensive.
    estimate = comb(len(waiting), remaining) * sum(
        comb(len(old), m) * perm(len(vacant) + m, remaining + m)
        for m in range(limit + 1)
    )
    enumerate_all = estimate <= 1_000_000
    for m in range(limit + 1):
        for moved in combinations(old, m):
            fixed_d = sum(_mismatch(records[p], zones[b]) for p, b in old.items()
                          if p not in moved)
            free = vacant | {old[p] for p in moved}
            for dest in permutations(free, m):
                if any(old[p] == b for p, b in zip(moved, dest)):
                    continue
                old_d = fixed_d + sum(_mismatch(records[p], zones[b])
                                      for p, b in zip(moved, dest))
                available = free.difference(dest)
                if enumerate_all:
                    for new in combinations(waiting, remaining):
                        w = incumbent_w + sum(r["W"] for r in new)
                        for beds in permutations(available, remaining):
                            d = old_d + sum(_mismatch(r, zones[b]) for r, b in zip(new, beds))
                            vectors.add((w, d, m))
                            count += 1
                else:
                    capacity = Counter(zones[b] for b in available)
                    key = frozenset(capacity.items())
                    if key not in cache:
                        cache[key] = _admit(waiting, capacity)
                    vectors.update((incumbent_w + w, old_d + d, m) for w, d in cache[key])
    info = ({"algorithm": "physical_bed_enumeration", "feasible_assignments": count}
            if enumerate_all else {"algorithm": "physical_moves_and_admission_dp"})
    return _front(vectors), info


def exact_front(rows, zones, previous, max_moves):
    """Return the exact set of (integer f1, f4, f5) at maximum occupancy.

    rows contains dicts with pid, W and zone. zones maps bed to zone,
    previous maps continuing patient to original bed. M must be 0, 1 or 2.
    """
    return _oracle(rows, zones, previous, max_moves)[0]


def _toy_check():
    zones = {"A": "A", "B": "B"}
    a, b, c, d = [dict(pid=p, zone=z, W=w) for p, z, w in
                  [("a", "A", 1800), ("b", "A", 1700), ("c", "B", 1600), ("d", "A", 1500)]]
    first = {(3500, 1, 0), (3400, 0, 0)}
    locked = {(3300, 2, 0), (3200, 1, 0)}
    _check(exact_front([a, b, c], zones, {}, 0) == first, "toy round 1")
    for m in (0, 1):
        expected = locked | ({(3300, 0, 1)} if m else set())
        actual, info = _oracle([b, c, d], zones, {"b": "B"}, m)
        _check(actual == expected and info["feasible_assignments"] == 2 * (1 + m),
               f"toy round 2 M={m}")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def _key(vector):
    return -vector[0], vector[1], vector[2]


def _verify_state(state, zones):
    # The runner serialized integer-keyed zone maps before computing the hash.
    payload = dict(rows=state["rows"], zones=zones, previous=state["previous"])
    _check(_digest(payload) == state["state_sha256"], "state hash mismatch")
    for row in state["rows"]:
        _check(row["clinical_hour"] == 24 + state.get("hour", 0)
               and row["clinical_hour"] - row["score_source_hour"] == row["score_age_hours"] >= 0
               and row["W"] == 1000 + row["score"] * 100, "invalid score or observation time")


def _verify_assignment(sol, state, zones, decision, budget):
    assigned, old = sol["assignment"], state["previous"]
    current = {r["pid"]: r for r in state["rows"]}
    weights = {r["pid"]: r["W"] for r in decision}
    beds = set(assigned.values())
    _check(old.keys() <= assigned.keys() <= current.keys() == weights.keys()
           and beds <= zones.keys()
           and len(beds) == len(assigned) == min(len(current), len(zones))
           and sorted(current.keys() - assigned.keys()) == sol["waiting"],
           "invalid beds, occupancy, incumbents or waiting list")
    load = Counter(zones[b] for b in beds)
    counts = [load[z] for z in set(zones.values())] or [0]
    d = sum(_mismatch(current[p], zones[b]) for p, b in assigned.items())
    moves = sum(assigned[p] != b for p, b in old.items())
    w = sum(current[p]["W"] for p in assigned)
    actual = [len(beds), w, 0, max(counts) - min(counts), d, moves]
    _check(moves <= budget and actual == sol["f"], "current objective or move budget")
    actual[1] = sum(weights[p] for p in assigned)
    _check(actual == sol["decision_f"], "decision objective mismatch")
    return actual[1], d, moves


def _verify_scan(state, zones, answer, label, budget=0, frozen=False):
    rows = state["frozen_rows"] if frozen else state["rows"]
    old = state["previous"]
    exact, info = _oracle(rows, zones, old, budget)
    _check(answer["complete"] and answer["max_moves"] == budget
           and answer["occupancy_floor"] == min(len(rows), len(zones))
           and answer["decision_rows_sha256"] == _digest(rows), f"{label}: scan settings")
    grid = answer["grid"]
    expected = {(d, m) for d in range(len(zones) + 1)
                for m in range(min(len(old), budget) + 1)}
    _check(len(grid) == len(expected) and {tuple(s["epsilon"]) for s in grid} == expected,
           f"{label}: incomplete or duplicate grid")
    statuses = Counter(cell["status"] for cell in grid)
    _check(statuses == answer["grid_status_counts"], f"{label}: status counts")
    for cell in grid:
        d, m = cell["epsilon"]
        # A dominated point cannot be lexicographically best under upper
        # bounds: its dominator satisfies the same bounds.
        best = min((v for v in exact if v[1] <= d and v[2] <= m), key=_key, default=None)
        trace = cell["stages"]
        context = f"{label} epsilon=({d},{m})"
        if best is None:
            _check(cell["status"] == "INFEASIBLE" and "assignment" not in cell
                   and len(trace) == 1 and trace[0]["status"] == "INFEASIBLE"
                   and trace[0]["objective"] == "f1", context)
        else:
            _check(cell["status"] == "OPTIMAL"
                   and _verify_assignment(cell, state, zones, rows, budget) == best
                   and [s["objective"] for s in trace] == ["f1", "f4", "f5"]
                   and all(s["status"] == "OPTIMAL" and s["value"] == s["bound"] == w
                           for s, w in zip(trace, best)), context)
    front = answer["front"]
    actual = {_verify_assignment(s, state, zones, rows, budget) for s in front}
    _check(actual == exact and len(front) == len(exact) and all(s in grid for s in front),
           f"{label}: incorrect or duplicate Pareto vector")
    _check(answer["selected"] in front
           and _verify_assignment(answer["selected"], state, zones, rows, budget)
           == min(exact, key=_key), f"{label}: wrong execution rule")
    return dict(label=label, max_moves=budget, decision_front=sorted(exact, key=_key),
                cells=len(grid), statuses=dict(statuses), **info)


def _verify_methods(state, zones, label, audits):
    methods = state["methods"]
    _verify_state(state, zones)
    current = _verify_scan(state, zones, methods["pareto"], label)
    audits.append(current)
    if "hour" in state:
        required = {"fcfs_matching", "current_score_greedy", "current_score_matching",
                    "frozen_score_greedy", "frozen_score_pareto"}
        audits.append(_verify_scan(state, zones, methods["frozen_score_pareto"],
                                   label + "_frozen", frozen=True))
    elif label == "static":
        required = {"weighted", "random_bed_reference", "fcfs_matching",
                    "sofa_greedy", "sofa_matching"}
    else:
        required = {"weighted", "current_score_greedy", "current_score_matching"}
    _check(required <= methods.keys(), f"{label}: missing baseline")
    for name, sol in methods.items():
        if name in ("pareto", "frozen_score_pareto"):
            continue
        rows = state["frozen_rows"] if name.startswith("frozen") else state["rows"]
        vector = _verify_assignment(sol, state, zones, rows, 0)
        if name == "weighted":
            def utility(v):
                return v[0] - sol["costs"]["mismatch"] * v[1] - sol["costs"]["move"] * v[2]

            best = min(current["decision_front"], key=lambda v: (-utility(v), _key(v)))
            _check(sol["costs"] == {"mismatch": 100, "move": 100}
                   and sol["status"] == "OPTIMAL" and best == vector
                   and utility(best) == sol["weighted_value"], "weighted baseline")
        else:
            arrivals = state.get("arrival_hours", {})
            waiting = [r for r in rows if r["pid"] not in state["previous"]]
            ranked = sorted(waiting, key=lambda r: (
                0 if name == "fcfs_matching" else -r["W"], arrivals.get(r["pid"], 0), r["pid"]))
            free = len(zones) - len(state["previous"])
            _check(sol["assignment"].keys() - state["previous"].keys()
                   == {r["pid"] for r in ranked[:free]}, f"{label}: {name} admission order")


def _verify_sizes(sizes, static, zones, audits):
    scenarios = {f"capacity_{n}": (n, None) for n in (15, 20, 25)}
    scenarios.update({f"sample_{seed}": (20, seed) for seed in range(42, 47)})
    _check(len(sizes) == len(scenarios) and {s["name"] for s in sizes} == scenarios.keys(),
           "unexpected size scenarios")
    for state in sizes:
        name, params = state["name"], state["parameters"]
        n, seed = scenarios[name]
        beds = {int(b): z for b, z in state["bed_zones"].items()}
        baseline = static["rows"]
        if seed is not None:
            baseline = sorted(random.Random(seed).sample(baseline, 20), key=lambda r: r["pid"])
        _check(params["sample_seed"] == seed and params["patient_count"] == len(baseline)
               and params["bed_count"] == n and params["max_moves"] == 0
               and _digest(params) == state["parameters_sha256"]
               and not state["previous"] and state["rows"] == baseline
               and set(state["bed_zones"]) == set(state["bed_names"])
               and len(set(state["bed_names"].values())) == n
               and Counter(beds.values()) == {g: n // 5 for g in zones.values()}
               and (n != 20 or beds == zones), f"{name}: sampling or capacity")
        _verify_methods(state, beds, name, audits)


def _verify_source(data, case_path, cohort_path):
    cohort_path = cohort_path or case_path.with_name("mixed_cohort.json")
    case_bytes, cohort_bytes = case_path.read_bytes(), cohort_path.read_bytes()
    hashes = {"case": hashlib.sha256(case_bytes).hexdigest(),
              "cohort": hashlib.sha256(cohort_bytes).hexdigest()}
    _check(hashes == data["metadata"]["source_sha256"], "input hash mismatch")
    case, cohort = json.loads(case_bytes), json.loads(cohort_bytes)
    snapshots = {(s["pid"], s["hour"]): s for s in cohort["snapshots"]}
    preferred = {p["pid"]: p["preferred_zone"] for p in cohort["patients"]}
    for state in [data["static"], *data["fixed_rolling"], *data["unified_rolling"]]:
        for row in state["rows"]:
            observed = snapshots[row["pid"], row["clinical_hour"]]
            _check(row["zone"] == preferred[row["pid"]]
                   and row["score_source_hour"] == observed["source_hour"]
                   and row["score"] == observed["score"] == sum(observed["components"].values()),
                   "patient score or zone differs from cohort")
    _check(case["bed_zones"] == data["bed_zones"] and case["bed_names"] == data["bed_names"]
           and sorted(case["static"]["rows"], key=lambda r: r["pid"]) == data["static"]["rows"],
           "changed static input or beds")
    for original, fixed in zip(case["rolling"], data["fixed_rolling"], strict=True):
        _check(original["predecision"] == fixed["previous"]
               and all(original[k] == fixed[k] for k in ("hour", "rows", "arrivals",
                                                           "simulated_departures")),
               "changed fixed snapshot")


def verify(data, case_path=None, cohort_path=None):
    _toy_check()
    if case_path:
        _verify_source(data, case_path, cohort_path)
    meta = data["metadata"]
    _check(_digest(meta["parameters"]) == meta["parameters_sha256"], "parameter hash mismatch")
    zones = {int(b): z for b, z in data["bed_zones"].items()}
    static, fixed, moves, unified = (data[k] for k in (
        "static", "fixed_rolling", "move_sensitivity", "unified_rolling"))
    patients = {r["pid"] for r in static["rows"]}
    hours = list(range(0, 14, 2))
    _check(len(zones) == 20 and len(patients) == 30 and not static["previous"]
           and [s["hour"] for s in fixed] == [s["hour"] for s in unified] == hours
           and [s["hour"] for s in moves] == [4, 8, 12], "unexpected case size or schedule")
    audits, first = [], {}
    _verify_methods(static, zones, "static", audits)
    _verify_sizes(data["size_sensitivity"], static, zones, audits)
    for state in fixed:
        for row in state["rows"]:
            first.setdefault(row["pid"], row)
        _check(state["arrival_hours"] == {r["pid"]: first[r["pid"]]["clinical_hour"] - 24
                                          for r in state["rows"]}, "arrival hour mismatch")
        expected = []
        for row in state["rows"]:
            initial = first[row["pid"]]
            expected.append(dict(row, W=initial["W"], score=initial["score"],
                                 weight=initial["weight"], score_source_hour=initial["score_source_hour"],
                                 score_age_hours=row["clinical_hour"] - initial["score_source_hour"]))
        _check(state["frozen_rows"] == expected, "frozen score is not first visible score")
        _verify_methods(state, zones, f"fixed_{state['hour']}", audits)
    for state in moves:
        hour = state["hour"]
        _verify_state(state, zones)
        _check(state["state_sha256"] == fixed[hour // 2]["state_sha256"],
               "sensitivity state differs from fixed state")
        for m in (0, 1, 2):
            answer = state["comparisons"][str(m)]
            if m == 0:
                _check(answer == fixed[hour // 2]["methods"]["pareto"], "M=0 scan not reused")
            audits.append(_verify_scan(state, zones, answer, f"moves_{hour}_M{m}", m))
            summary = state["highest_f1"][str(m)]
            chosen = answer["selected"]
            moved = sorted(p for p, b in state["previous"].items() if chosen["assignment"][p] != b)
            _check(summary["moved_patients"] == moved
                   and all(summary[k] == chosen[k] for k in ("assignment", "f")), "move summary")
    occupied, departed = {}, set()
    rng = random.Random(meta["parameters"]["departure_seed"])
    pending = patients - {r["pid"] for r in fixed[0]["rows"]}
    for state in unified:
        hour = state["hour"]
        _verify_state(state, zones)
        arrivals, leaves = set(state["arrivals"]), set(state["simulated_departures"])
        expected_leaves = set(rng.sample(sorted(occupied), 2)) if hour in (4, 8, 12) else set()
        _check(arrivals == set(fixed[hour // 2]["arrivals"]) and arrivals <= pending
               and leaves == expected_leaves,
               "invalid rolling events")
        departed.update(leaves)
        pending -= arrivals
        _check(state["previous"] == {p: b for p, b in occupied.items() if p not in leaves}
               and set(state["pending"]) == pending and set(state["discharged_total"]) == departed
               and patients - pending - departed == {r["pid"] for r in state["rows"]},
               "rolling incumbent or population mismatch")
        audits.append(_verify_scan(state, zones, state["pareto"], f"unified_{hour}"))
        chosen = state["pareto"]["selected"]
        occupied = state["occupied"]
        _check(chosen == state["executed"] and occupied == chosen["assignment"]
               and state["waiting"] == chosen["waiting"], "execution differs from selection")
    solved = [a for a in audits if not a["label"].endswith("_M0")]
    statuses = Counter()
    for audit in solved:
        statuses.update(audit["statuses"])
    return dict(status="passed", source_files_checked=bool(case_path), two_bed_check=True,
                scans=len(audits), cells=sum(a["cells"] for a in audits),
                scans_excluding_reused_M0=len(solved), cells_excluding_reused_M0=sum(statuses.values()),
                statuses_excluding_reused_M0=dict(statuses),
                vector_columns=["decision_f1", "f4", "f5"], audits=audits)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--case", type=Path, help="Also check original case and cohort inputs")
    parser.add_argument("--cohort", type=Path, help="Defaults to mixed_cohort.json beside --case")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.cohort and not args.case:
        parser.error("--cohort requires --case")
    if args.case and not args.cohort:
        args.cohort = args.case.with_name("mixed_cohort.json")
    raw = args.results.read_bytes()
    report = verify(json.loads(raw), args.case, args.cohort)
    report["results_sha256"] = hashlib.sha256(raw).hexdigest()
    if args.out:
        sources = {p.resolve() for p in (args.results, args.case, args.cohort) if p}
        _check(args.out.resolve() not in sources, "output must not overwrite an input")
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Independent audit passed: {report['scans']} scans, {report['cells']} cells "
          f"(including repeated M=0); original inputs checked: {report['source_files_checked']}")


if __name__ == "__main__":
    main()
