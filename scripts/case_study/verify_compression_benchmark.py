"""Audit paired bed/zone runs with a standard-library oracle independent of CP-SAT.

An audit can pass with unresolved cells. Only OPTIMAL and first-stage
INFEASIBLE are proofs. The audit always reports these separately from
FEASIBLE and UNKNOWN, even if the last incumbent attains the oracle value.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import random
from collections import Counter
from math import isfinite
from pathlib import Path

if __package__:
    from .verify_research_comparisons import exact_front
else:
    from verify_research_comparisons import exact_front


FORMS = ("bed", "zone")
OBJECTIVES = ("f1", "f4", "f5")
PROVED = {"OPTIMAL", "INFEASIBLE"}


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _state(scenario):
    name, rows = scenario["name"], scenario["rows"]
    records = {r["pid"]: r for r in rows}
    zones = {int(b): z for b, z in scenario["zones"].items()}
    old, budget = scenario["previous"], scenario["max_moves"]
    _check(records and len(records) == len(rows) and zones
           and len(zones) == len(scenario["zones"]), f"{name}: duplicate or empty input")
    _check(all(type(r["score"]) is int and 0 <= r["score"] <= 12
               and r["W"] == 1000 + 100 * r["score"] and r["zone"] for r in rows),
           f"{name}: invalid score, priority or preference")
    exact = exact_front(rows, zones, old, budget)
    saved = scenario["oracle_front"]
    _check(exact and len(saved) == len(exact) and set(map(tuple, saved)) == exact,
           f"{name}: recorded oracle front differs from independent recomputation")
    limit = min(budget, len(old))
    highest = min(exact, key=lambda v: (-v[0], v[1], v[2]))
    probes = {(min(v[1] for v in exact), limit), (highest[1], limit), (len(zones), limit)}
    if limit:
        probes.add((len(zones), 0))
    _check(set(map(tuple, scenario["probes"])) == probes, f"{name}: incorrect probes")
    return records, zones, old, exact


def _allocation(run, records, zones, old, label):
    assigned = run["assignment"]
    beds = set(assigned.values())
    _check(old.keys() <= assigned.keys() <= records.keys() and beds <= zones.keys()
           and len(beds) == len(assigned) == min(len(records), len(zones))
           and run["waiting"] == sorted(records.keys() - assigned.keys()),
           f"{label}: invalid allocation, occupancy or waiting list")
    counts = Counter(dict.fromkeys(zones.values(), 0))
    counts.update(zones[b] for b in beds)
    priority = sum(records[p]["W"] for p in assigned)
    misses = sum(records[p]["zone"] != zones[b] for p, b in assigned.items())
    moves = sum(assigned[p] != b for p, b in old.items())
    spread = max(counts.values()) - min(counts.values())
    e4, e5 = run["epsilon"]
    _check(run["f"] == [len(beds), priority, 0, spread, misses, moves]
           and misses <= e4 and moves <= e5, f"{label}: invalid objectives or epsilon")
    if run["form"] == "zone":
        _check(all(assigned[p] == b or zones[assigned[p]] != zones[b] for p, b in old.items()),
               f"{label}: zone reconstruction moved an incumbent within their zone")
    return priority, misses, moves


def _run(run, state, budget, label, ordered_beds=False):
    records, zones, old, exact = state
    width = len(zones) if run["form"] == "bed" else len(set(zones.values()))
    locks = len(old) if budget == 0 else 0
    added_order = len(zones) - len(set(zones.values())) if ordered_beds and run["form"] == "bed" else 0
    _check(run["n_variables"] == len(records) * width
           and run["n_proto_variables"] >= run["n_variables"]
           and run["n_constraints"] == len(records) + width + 4 + locks + added_order,
           f"{label}: unexpected model size")
    trace, status = run["stages"], run["status"]
    _check(1 <= len(trace) <= 3 and status in PROVED | {"FEASIBLE", "UNKNOWN"}
           and trace[-1]["status"] == status and all(t["status"] == "OPTIMAL" for t in trace[:-1])
           and [t["objective"] for t in trace] == list(OBJECTIVES[:len(trace)]),
           f"{label}: invalid stage order or status")
    times = [run[k] for k in ("runtime_seconds", "model_build_seconds", "solve_seconds",
                             "reconstruction_seconds")] + [t["wall_seconds"] for t in trace]
    _check(all(isfinite(t) and t >= 0 for t in times) and times[0] > 0
           and abs(sum(times[4:]) - times[2]) < 1e-6 and sum(times[1:4]) <= times[0] + 1e-4,
           f"{label}: invalid timing")
    e4, e5 = run["epsilon"]
    best = min((v for v in exact if v[1] <= e4 and v[2] <= e5),
               key=lambda v: (-v[0], v[1], v[2]), default=None)
    if status == "INFEASIBLE":
        _check(len(trace) == 1 and best is None, f"{label}: invalid infeasibility claim")
    if status == "OPTIMAL":
        _check(len(trace) == 3, f"{label}: truncated optimality proof")
    solved = trace[:-1] if status in {"INFEASIBLE", "UNKNOWN"} else trace
    if not solved:
        _check(not {"assignment", "waiting", "f"}.intersection(run),
               f"{label}: solution without incumbent")
        return None
    _check(best is not None, f"{label}: incumbent for infeasible cell")
    actual = _allocation(run, records, zones, old, label)
    _check(run["assignment_stage"] == solved[-1]["objective"],
           f"{label}: wrong incumbent stage")
    for i, stage in enumerate(solved):
        value, bound = stage["value"], stage["bound"]
        _check(value == actual[i] and isfinite(bound), f"{label}: stage/incumbent disagreement")
        if stage["status"] == "OPTIMAL":
            _check(value == best[i] and abs(bound - value) <= 1e-6,
                   f"{label}: incorrect {OBJECTIVES[i]} optimum or bound")
        else:
            # Earlier objectives were fixed at proved optima, so the oracle
            # gives the exact optimum for this unfinished stage too.
            valid = value <= best[i] <= bound + 1e-6 if i == 0 else bound - 1e-6 <= best[i] <= value
            _check(valid, f"{label}: invalid incumbent or bound on unfinished stage")
    return actual


def _plan(scenario, repeats):
    limit = min(scenario["max_moves"], len(scenario["previous"]))
    beds = len(scenario["zones"])
    probes = [tuple(e) for e in scenario["probes"]]
    _check(len(set(probes)) == len(probes)
           and all(0 <= d <= beds and 0 <= m <= limit for d, m in probes),
           f"{scenario['name']}: duplicate or invalid probe")
    if scenario["full_grid"]:
        for m in range(limit + 1):
            for d in range(beds + 1):
                yield "full_grid", 1, (d, m)
    for e in probes:
        for rep in range(1, repeats + 1):
            yield "probe", rep, e


def verify(data):
    """Check the declared plan, every stage, all saved beds and paired proofs."""
    metadata = data["metadata"]
    repeats = metadata["probe_repetitions"]
    _check(metadata["workers"] == 1 and metadata["solver_seed"] == 0
           and metadata["max_time_per_stage"] > 0, "unexpected solver settings")
    _check(type(repeats) is int and repeats > 0, "invalid probe repetitions")
    runs = {}
    for index, run in enumerate(data["runs"]):
        pair, pos = divmod(index, 2)
        _check(run["pair_index"] == pair and run["order_in_pair"] == pos
               and run["form"] == FORMS[(pair + pos) % 2], f"invalid run order at {index}")
        key = run["scenario"], run["mode"], run["rep"], tuple(run["epsilon"]), run["form"]
        _check(key not in runs, f"duplicate run {key}")
        runs[key] = run
    audits = {}
    counts = Counter()
    statuses = {form: Counter() for form in FORMS}
    for scenario in data["scenarios"]:
        name = scenario["name"]
        _check(name not in audits, f"duplicate scenario {name}")
        state = _state(scenario)
        summary = Counter()
        grid = {form: set() for form in FORMS}
        unresolved = Counter()
        for mode, rep, epsilon in _plan(scenario, repeats):
            pair = []
            indices = set()
            for form in FORMS:
                key = name, mode, rep, epsilon, form
                _check(key in runs, f"missing run {key}")
                run = runs.pop(key)
                indices.add(run["pair_index"])
                ordered_beds = data["metadata"].get("bed_baseline") == "ordered within-zone occupant ranks"
                _check(not ordered_beds or not scenario["previous"], "Ordered baseline is static only")
                vector = _run(run, state, scenario["max_moves"], str(key), ordered_beds)
                if ordered_beds and run["form"] == "bed" and "assignment" in run:
                    ranks = {r["pid"]: i + 1 for i, r in enumerate(scenario["rows"])}
                    occupants = {b: ranks[p] for p, b in run["assignment"].items()}
                    for zone in set(state[1].values()):
                        sequence = [occupants.get(b, len(ranks) + 1) for b, z in sorted(state[1].items()) if z == zone]
                        _check(sequence == sorted(sequence), f"{key}: noncanonical bed order")
                status = run["status"]
                statuses[form][status] += 1
                pair.append((status, vector))
                if mode == "full_grid":
                    if status == "OPTIMAL":
                        grid[form].add(vector)
                    elif status not in PROVED:
                        unresolved[form] += 1
            _check(len(indices) == 1, f"{name}: measurements were not paired")
            if all(status in PROVED for status, _ in pair):
                _check(pair[0] == pair[1], f"{name}: paired proof mismatch at {epsilon}")
                summary["paired_optimal" if pair[0][0] == "OPTIMAL" else "paired_infeasible"] += 1
            else:
                summary["unresolved_pairs"] += 1
        _check(summary, f"{name}: empty run plan")
        counts.update(summary)
        audits[name] = dict(pairs=sum(summary.values()), oracle_points=len(state[-1]), **summary)
        if scenario["full_grid"]:
            audits[name]["grid_complete"] = {form: not unresolved[form] for form in FORMS}
            for form in FORMS:
                if not unresolved[form]:
                    _check(grid[form] == state[-1], f"{name}: {form} grid missed an oracle point")
    _check(audits and not runs, f"empty benchmark or unplanned runs: {len(runs)}")
    return dict(status="passed", scenarios=len(audits), runs=len(data["runs"]),
                pairs=sum(counts.values()), paired_optimal=counts["paired_optimal"],
                paired_infeasible=counts["paired_infeasible"],
                unresolved_pairs=counts["unresolved_pairs"], statuses=statuses, audits=audits)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--case", type=Path)
    parser.add_argument("--cohort", type=Path)
    args = parser.parse_args()
    raw = args.results.read_bytes()
    data = json.loads(raw)
    report = verify(data)
    if args.case and args.cohort:
        for name, path in (("case", args.case), ("expanded_cohort", args.cohort)):
            _check(hashlib.sha256(path.read_bytes()).hexdigest() == data["metadata"]["source_sha256"][name],
                   f"{name}: source hash mismatch")
        case = json.loads(args.case.read_text(encoding="utf-8"))
        cohort = json.loads(args.cohort.read_text(encoding="utf-8"))
        baseline = sorted((dict(pid=r["pid"], score=r["score"], W=r["W"], zone=r["zone"])
                           for r in cohort["snapshots"] if r["hour"] == 24), key=lambda r: r["pid"])
        _check(len(baseline) == len({p["pid"] for p in baseline}) == 60, "invalid expanded cohort")
        _check(not ({p["pid"] for p in baseline} & {p["pid"] for p in case["static"]["rows"]}), "pseudonym collision")
        for scenario in data["scenarios"]:
            name, rows = scenario["name"], scenario["rows"]
            if name == "reference_30_20":
                expected = case["static"]["rows"]
            elif name.startswith("rolling_T"):
                hour = int(name.split("_")[1][1:])
                state = next(s for s in case["rolling"] if s["hour"] == hour)
                expected = state["rows"]
                _check(scenario["previous"] == state["predecision"], f"{name}: original incumbents changed")
            elif name.startswith("real40_20_s"):
                seed = int(name.rsplit("s", 1)[1])
                expected = random.Random(seed).sample(baseline, 40)
            elif name.startswith("real60_"):
                expected = baseline
            elif name == "real90_45":
                expected = baseline + case["static"]["rows"]
            elif name.startswith("real_rolling57_30"):
                events = scenario["events"]
                expected = [dict(pid=r["pid"], score=r["score"], W=r["W"], zone=r["zone"])
                            for r in cohort["snapshots"] if r["hour"] == 28 and r["pid"] not in events["departed"]]
                _check(len(events["departed"]) == 3 and len(scenario["previous"]) == 27, "expanded rolling counts")
            elif name.startswith("synthetic"):
                n = int(name.split("_")[0].removeprefix("synthetic"))
                expected = [dict(pid=f"S{i+1:03}", score=r["score"], W=r["W"], zone=r["zone"])
                            for i, r in enumerate(random.Random(1000 + n).choices(baseline, k=n))]
            else:
                raise ValueError(f"Unrecognized scenario {name}")
            _check(rows == sorted(expected, key=lambda r: r["pid"]), f"{name}: input rows differ from source")
        report["source_inputs_checked"] = True
    report["results_sha256"] = hashlib.sha256(raw).hexdigest()
    if args.out:
        _check(args.out.resolve() != args.results.resolve(), "cannot overwrite input")
        args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Audit passed: {report['runs']} runs, {report['paired_optimal']} optimal pairs, "
          f"{report['paired_infeasible']} infeasible pairs, {report['unresolved_pairs']} unresolved pairs.")


if __name__ == "__main__":
    main()
