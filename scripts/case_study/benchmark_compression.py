"""Paired CP-SAT comparison of the original and compressed ICU formulations.

All scenarios use the research model's maximum occupancy, weights, mismatch
and movement definitions. Only the representation of assignment changes.
Timing is serial and alternates formulation order. The independent oracle is
computed before timed solves. No patient-level source identifiers are exported.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
from collections import Counter
from pathlib import Path
from time import perf_counter

import ortools
from ortools.sat.python import cp_model

from research_model import _assign_beds, _build, _check_input, evaluate, validate
from verify_research_comparisons import exact_front


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_zones(n):
    labels = ("ISO", "MICU", "SICU", "CCU", "NICU")
    if n % len(labels):
        raise ValueError("Expected equal capacity integer zones")
    return {i + 1: labels[i // (n // len(labels))] for i in range(n)}


def build_bed(rows, zones, previous, max_moves, ordered_beds=False):
    model = cp_model.CpModel()
    x = {(r["pid"], b): model.new_bool_var(f"x_{r['pid']}_{b}") for r in rows for b in sorted(zones)}
    for r in rows:
        p = r["pid"]
        admission = sum(x[p, b] for b in zones)
        model.add(admission == 1 if p in previous else admission <= 1)
        if p in previous and max_moves == 0:
            model.add(x[p, previous[p]] == 1)
    for b in sorted(zones):
        model.add(sum(x[r["pid"], b] for r in rows) <= 1)
    model.add(sum(x.values()) == min(len(rows), len(zones)))
    f1 = sum(r["W"] * x[r["pid"], b] for r in rows for b in zones)
    f4 = sum(x[r["pid"], b] for r in rows for b in zones if zones[b] != r["zone"])
    f5 = sum(1 - x[p, b] for p, b in previous.items())
    model.add(f5 <= max_moves)
    if ordered_beds:
        if previous:
            raise ValueError("Occupant-rank symmetry breaking is only valid without incumbent beds")
        # Each static solution has an equivalent within-zone permutation with
        # occupants sorted by rank and empty beds last. The constraints add no
        # variables and retain all achievable static objective vectors.
        empty_rank = len(rows) + 1
        for zone in sorted(set(zones.values())):
            beds = sorted(b for b, g in zones.items() if g == zone)
            ranks = [empty_rank + sum((i + 1 - empty_rank) * x[r["pid"], b]
                                       for i, r in enumerate(rows)) for b in beds]
            for left, right in zip(ranks, ranks[1:]):
                model.add(left <= right)
    return model, x, (f1, f4, f5)


def solve_cell(scenario, epsilon, form, limit, symmetry_level=2, ordered_beds=False):
    rows, zones, previous = scenario["rows"], scenario["zones"], scenario["previous"]
    max_moves = scenario["max_moves"]
    _check_input(rows, zones, previous, max_moves)
    started = perf_counter()
    if form == "bed":
        model, variables, (f1, f4, f5) = build_bed(rows, zones, previous, max_moves, ordered_beds)
    else:
        model, variables, (f1, f4, f5) = _build(rows, zones, previous, max_moves)
    model.add(f4 <= epsilon[0])
    model.add(f5 <= epsilon[1])
    n_variables = len(variables)
    n_proto_variables = len(model.proto.variables)
    n_constraints = len(model.proto.constraints)
    model_build_seconds = perf_counter() - started
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = limit
    solver.parameters.symmetry_level = symmetry_level
    stages = []
    placement = None
    assignment_stage = None
    reconstruct_seconds = 0.0
    solve_seconds = 0.0
    for name, expr, maximize in (("f1", f1, True), ("f4", f4, False), ("f5", f5, False)):
        model.maximize(expr) if maximize else model.minimize(expr)
        status = solver.solve(model)
        solve_seconds += solver.wall_time
        trace = {"objective": name, "status": solver.status_name(status),
                 "wall_seconds": solver.wall_time, "branches": solver.num_branches,
                 "conflicts": solver.num_conflicts, "deterministic_time": solver.response_proto.deterministic_time}
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            trace.update(value=solver.value(expr), bound=solver.best_objective_bound)
            # Extract the incumbent at every feasible stage, identically for both
            # formulations, so a later timeout preserves its last known schedule.
            before_reconstruct = perf_counter()
            chosen = {p: key for (p, key), variable in variables.items() if solver.value(variable)}
            placement = _assign_beds(chosen, zones, previous) if form == "zone" else dict(sorted(chosen.items()))
            assignment_stage = name
            reconstruct_seconds += perf_counter() - before_reconstruct
        stages.append(trace)
        if status != cp_model.OPTIMAL:
            if status == cp_model.INFEASIBLE and len(stages) != 1:
                raise RuntimeError("Infeasible after fixing a certified optimum")
            break
        model.add(expr == solver.value(expr))
    result = dict(status=stages[-1]["status"], stages=stages, n_variables=n_variables, n_proto_variables=n_proto_variables,
                  n_constraints=n_constraints, model_build_seconds=model_build_seconds,
                  solve_seconds=solve_seconds, reconstruction_seconds=reconstruct_seconds)
    if placement is not None:
        result.update(assignment=placement, assignment_stage=assignment_stage,
                      waiting=sorted({r["pid"] for r in rows} - set(placement)),
                      f=evaluate(rows, zones, placement, previous))
        validate(rows, zones, result, previous, max_moves)
        if result["f"][4] > epsilon[0] or result["f"][5] > epsilon[1]:
            raise RuntimeError("Epsilon violated")
    result["runtime_seconds"] = perf_counter() - started
    return result


def scenario(name, kind, rows, zones, previous=None, max_moves=0, *, source, full_grid=False):
    previous = previous or {}
    rows = sorted(rows, key=lambda r: r["pid"])
    front = sorted(exact_front(rows, zones, previous, max_moves), key=lambda v: (-v[0], v[1], v[2]))
    e5 = min(max_moves, len(previous))
    min_d = min(v[1] for v in front)
    # Select three fixed, data-dependent bounds before timing either model:
    # the tight feasible mismatch bound, the best-service point's mismatch,
    # and fully relaxed mismatch. Include a lock-bed diagnostic dynamically.
    probes = [(min_d, e5), (front[0][1], e5), (len(zones), e5)]
    if previous and e5:
        probes.append((len(zones), 0))
    probes = sorted(set(probes))
    return dict(name=name, kind=kind, rows=rows, zones=zones, previous=previous,
                max_moves=max_moves, source=source, full_grid=full_grid,
                probes=[list(v) for v in probes], oracle_front=[list(v) for v in front])


def case_scenarios(case):
    zones = {int(b): zone for b, zone in case["bed_zones"].items()}
    scenarios = [scenario("reference_30_20", "static", case["static"]["rows"], zones,
                          source="original mixed cohort", full_grid=True)]
    for step in (8, 12):
        item = next(r for r in case["rolling"] if r["hour"] == step)
        scenarios.append(scenario(f"rolling_T{step}_M2", "dynamic", item["rows"], zones,
                                  item["predecision"], 2, source="original fixed rolling state",
                                  full_grid=step == 8))
    return scenarios


def expanded_scenarios(cohort, original_rows):
    all_rows = cohort["snapshots"]
    baseline = sorted((dict(pid=r["pid"], score=r["score"], W=r["W"], zone=r["zone"])
                       for r in all_rows if r["hour"] == 24), key=lambda r: r["pid"])
    if len(baseline) < 60 or len({r["pid"] for r in baseline}) != len(baseline):
        raise ValueError("Expanded cohort must contain at least 60 distinct baseline patients")
    out = []
    for seed in (42, 43, 44):
        rng = random.Random(seed)
        subset = rng.sample(baseline, 40)
        out.append(scenario(f"real40_20_s{seed}", "static", subset, make_zones(20),
                            source=f"held-out real complete cases; sample seed {seed}"))
    subset = random.Random(42).sample(baseline, 60)
    out.append(scenario("real60_30", "static", subset, make_zones(30), source="held-out real complete cases"))
    out.append(scenario("real60_40", "static", subset, make_zones(40), source="held-out real complete cases", full_grid=True))
    combined = baseline + original_rows
    if len({r["pid"] for r in combined}) != len(combined):
        raise ValueError("Combined patient pseudonyms overlap")
    out.append(scenario("real90_45", "static", combined, make_zones(45),
                        source="original 30 plus 60 additional distinct real complete cases"))
    # Construct a new fixed rolling state with an explicit admission rule. This
    # is an independent computational experiment, not a patient outcome forecast.
    dynamic_zones = make_zones(30)
    initial = random.Random(45).sample(baseline, 50)
    initial_ids = {r["pid"] for r in initial}
    free = set(dynamic_zones)
    occupied = {}
    for r in sorted(initial, key=lambda r: (-r["W"], r["pid"]))[:30]:
        matches = [b for b in sorted(free) if dynamic_zones[b] == r["zone"]]
        bed = matches[0] if matches else min(free)
        occupied[r["pid"]] = bed
        free.remove(bed)
    departed = set(random.Random(1942).sample(sorted(occupied), 3))
    previous = {p: b for p, b in occupied.items() if p not in departed}
    later_rows = [dict(pid=r["pid"], score=r["score"], W=r["W"], zone=r["zone"])
                  for r in all_rows if r["hour"] == 28 and r["pid"] not in departed]
    for budget in (0, 2):
        state = scenario(f"real_rolling57_30_M{budget}", "dynamic", later_rows, dynamic_zones,
                         previous, budget, source="60 additional real cases, simulated arrival and release")
        state["events"] = dict(initial_visible=50, incoming=sorted(set(r["pid"] for r in baseline) - initial_ids),
                               departed=sorted(departed), clinical_hour=28, incumbent_rule="score greedy preferred first")
        out.append(state)
    # Larger computational stress scenarios use synthetic independent draws of
    # empirical (score, preferred zone) pairs, not extra clinical subjects.
    for n, beds in ((120, 60), (240, 120)):
        rng = random.Random(1000 + n)
        synthetic = [dict(pid=f"S{i+1:03}", score=r["score"], W=r["W"], zone=r["zone"])
                     for i, r in enumerate(rng.choices(baseline, k=n))]
        out.append(scenario(f"synthetic{n}_{beds}", "static", synthetic, make_zones(beds),
                            source="synthetic empirical joint-distribution resampling"))
    return out


def tasks(scenarios, repetitions):
    for state in scenarios:
        if state["full_grid"]:
            for e5 in range(min(state["max_moves"], len(state["previous"])) + 1):
                for e4 in range(len(state["zones"]) + 1):
                    yield state, "full_grid", 1, [e4, e5]
        for rep in range(1, repetitions + 1):
            for epsilon in state["probes"]:
                yield state, "probe", rep, epsilon


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, type=Path)
    parser.add_argument("--cohort", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--ordered-baseline", action="store_true", help="Static supplemental probes with explicit bed symmetry breaking")
    args = parser.parse_args()
    if not args.pilot and args.cohort is None:
        parser.error("Expanded cohort required for the main run")
    if args.seconds <= 0 or args.repetitions < 1:
        parser.error("Positive time and repetition budgets required")
    input_hashes = {"case": file_hash(args.case)}
    case = json.loads(args.case.read_text(encoding="utf-8"))
    scenarios = case_scenarios(case)
    if args.pilot:
        scenarios = scenarios[:1]
        scenarios[0]["full_grid"] = False
    else:
        input_hashes["expanded_cohort"] = file_hash(args.cohort)
        scenarios.extend(expanded_scenarios(json.loads(args.cohort.read_text(encoding="utf-8")), case["static"]["rows"]))
    if args.ordered_baseline:
        scenarios = [s for s in scenarios if s["name"] in ("reference_30_20", "real60_40", "real90_45")]
        for state in scenarios:
            state["full_grid"] = False
    # Both solvers warm up outside the measured schedule.
    warm = scenarios[0]
    for form in ("bed", "zone"):
        solve_cell(warm, [len(warm["zones"]), 0], form, args.seconds, ordered_beds=args.ordered_baseline)
    planned = list(tasks(scenarios, args.repetitions))
    runs = []
    print(f"{len(scenarios)} scenarios, {len(planned)} paired cells", flush=True)
    for index, (state, mode, rep, epsilon) in enumerate(planned):
        sequence = ("bed", "zone") if index % 2 == 0 else ("zone", "bed")
        pair = []
        for order, form in enumerate(sequence):
            result = solve_cell(state, epsilon, form, args.seconds, ordered_beds=args.ordered_baseline)
            result.update(scenario=state["name"], mode=mode, rep=rep, epsilon=epsilon,
                          form=form, pair_index=index, order_in_pair=order)
            runs.append(result)
            pair.append(f"{form} {result['status']} {result['runtime_seconds']:.3f}s")
        if mode == "probe" or index % 10 == 0:
            print(f"{index+1}/{len(planned)} {state['name']} {mode} {rep} {epsilon}: {' / '.join(pair)}", flush=True)
    if file_hash(args.case) != input_hashes["case"] or (args.cohort and not args.pilot and file_hash(args.cohort) != input_hashes["expanded_cohort"]):
        raise RuntimeError("Input changed during measurement")
    payload = dict(schema_version=1, metadata=dict(
        ortools_version=ortools.__version__, python=platform.python_version(),
        platform=platform.platform(), processor=platform.processor(), logical_cpus=os.cpu_count(),
        probe_repetitions=args.repetitions, max_time_per_stage=args.seconds,
        solver_seed=0, workers=1, symmetry_level=2, pilot=args.pilot,
        bed_baseline="ordered within-zone occupant ranks" if args.ordered_baseline else "native CP-SAT symmetry handling",
        timing="serial alternating form order; warm-up excluded; oracle excluded",
        source_sha256=input_hashes), scenarios=scenarios, runs=runs)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(args.output)
    print(f"Saved {args.output}", flush=True)


if __name__ == "__main__":
    main()
