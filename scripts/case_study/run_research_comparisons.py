"""Run consistent static, fixed-state and closed-loop ICU scheduling comparisons."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
from pathlib import Path
from time import perf_counter

import ortools
from research_model import MAX_TIME_SECONDS, OBJECTIVES, SOLVER_SEED, evaluate, solve_front, solve_weighted, validate


RANDOM_BED_SEED = 43
DEPARTURE_SEED = 1942
MISMATCH_COST = 100
MOVE_COST = 100


def digest(value):
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_case(case_path, cohort_path):
    case = json.loads(case_path.read_text(encoding="utf-8"))
    cohort = json.loads(cohort_path.read_text(encoding="utf-8"))
    zones = {int(b): z for b, z in case["bed_zones"].items()}
    bed_names = {int(b): name for b, name in case["bed_names"].items()}
    preferred = {p["pid"]: p["preferred_zone"] for p in cohort["patients"]}
    require(len(preferred) == 30 and all(re.fullmatch(r"P\d{2}", p) for p in preferred),
            "Expected 30 unique case patient pseudonyms.")
    require(len(zones) == 20 and set(zones) == set(bed_names),
            "Expected 20 beds with matching names.")
    snapshots = {(r["pid"], r["hour"]): r for r in cohort["snapshots"]}
    require(len(snapshots) == len(cohort["snapshots"]), "Duplicate patient-hour snapshot.")

    def snapshot(ids, hour):
        clinical_hour = 24 + hour
        rows = []
        for pid in sorted(ids):
            record = snapshots[pid, clinical_hour]
            score = record["score"]
            require(record["source_hour"] <= clinical_hour, f"Future score for {pid}.")
            rows.append(dict(pid=pid, score=score, weight=1 + score / 10,
                             W=1000 + 100 * score, zone=preferred[pid],
                             clinical_hour=clinical_hour, score_source_hour=record["source_hour"],
                             score_age_hours=record["score_age_hours"]))
        return rows

    def verify_snapshot(stored, hour):
        reconstructed = snapshot([r["pid"] for r in stored], hour)
        require(reconstructed == sorted(stored, key=lambda r: r["pid"]),
                f"Stored and reconstructed snapshots differ at T+{hour}.")
        return reconstructed

    static_rows = verify_snapshot(case["static"]["rows"], 0)
    steps = case["rolling"]
    require([s["hour"] for s in steps] == list(range(0, 14, 2)),
            "Expected seven stored decisions at 2-hour intervals.")
    for s in steps:
        verify_snapshot(s["rows"], s["hour"])
        require(not s["old_ward"], "The research case assumes zero ward capacity.")
    require(case["params"]["isolation_mode"] == "off_missing_need_labels"
            and case["params"]["ventilator_mode"] == "not_in_scope",
            "Unexpected constraint configuration.")
    return case, zones, bed_names, static_rows, snapshot, set(preferred)


def ordered_patients(rows, entry, by_score):
    if by_score:
        return [r["pid"] for r in sorted(rows, key=lambda r: (-r["W"], entry[r["pid"]], r["pid"]))]
    return [r["pid"] for r in sorted(rows, key=lambda r: (entry[r["pid"]], r["pid"]))]


def heuristic(rows, zones, previous, entry, *, by_score, matching, random_beds=False):
    start = perf_counter()
    preferred = {r["pid"]: r["zone"] for r in rows}
    assignment = dict(previous)
    free = set(zones) - set(previous.values())
    ordered = [p for p in ordered_patients(rows, entry, by_score) if p not in previous]
    selected = ordered[:len(free)]
    if random_beds:
        beds = sorted(free)
        random.Random(RANDOM_BED_SEED).shuffle(beds)
        assignment.update(zip(selected, beds))
    elif matching:
        # Once the ranked admission set is fixed, each patient has one preferred
        # zone. Exhaust same-zone matches before filling remaining beds.
        for p in selected:
            candidates = [b for b in sorted(free) if zones[b] == preferred[p]]
            if candidates:
                assignment[p] = candidates[0]
                free.remove(candidates[0])
        assignment.update(zip((p for p in selected if p not in assignment), sorted(free)))
    else:
        # Sequential priority rule used in the original case.
        for p in selected:
            candidates = [b for b in sorted(free) if zones[b] == preferred[p]]
            bed = candidates[0] if candidates else min(free)
            assignment[p] = bed
            free.remove(bed)
    result = dict(status="HEURISTIC", assignment=assignment,
                  waiting=sorted(set(preferred) - set(assignment)),
                  f=evaluate(rows, zones, assignment, previous),
                  runtime_seconds=perf_counter() - start)
    validate(rows, zones, result, previous, 0)
    return result


def evaluate_solution(solution, decision_rows, current_rows, zones, previous, max_moves):
    """Retain the decision objective and evaluate every saved solution on current scores."""
    validate(decision_rows, zones, solution, previous, max_moves)
    result = dict(solution)
    result["decision_f"] = list(solution["f"])
    result["f"] = evaluate(current_rows, zones, result["assignment"], previous)
    validate(current_rows, zones, result, previous, max_moves)
    return result


def evaluate_front(answer, decision_rows, current_rows, zones, previous, max_moves):
    require(answer["complete"], "Pareto scan was incomplete.")
    require(bool(answer["front"]), "Pareto scan gave no feasible point.")

    def reevaluate(solution):
        return evaluate_solution(solution, decision_rows, current_rows, zones, previous, max_moves)

    result = dict(answer)
    result["front"] = [reevaluate(s) for s in answer["front"]]
    result["selected"] = reevaluate(answer["selected"])
    result["grid"] = [
        reevaluate(cell) if "assignment" in cell else cell for cell in answer["grid"]
    ]
    result["decision_rows_sha256"] = digest(decision_rows)
    return result


def state_record(rows, zones, previous):
    payload = dict(rows=rows, zones=zones, previous=previous)
    return dict(rows=rows, previous=previous, state_sha256=digest(payload))


def pareto(rows, zones, previous, *, max_moves=0, current_rows=None):
    if current_rows is None:
        current_rows = rows
    answer = solve_front(rows, zones, previous, max_moves)
    return evaluate_front(answer, rows, current_rows, zones, previous, max_moves)


def direct_baseline(rows, zones, previous, entry, **kwargs):
    result = heuristic(rows, zones, previous, entry, **kwargs)
    return evaluate_solution(result, rows, rows, zones, previous, 0)


def static_comparison(case, rows, zones):
    entry = {r["pid"]: 0 for r in rows}
    previous = {}
    methods = dict(
        random_bed_reference=direct_baseline(rows, zones, previous, entry,
                                            by_score=True, matching=False, random_beds=True),
        fcfs_matching=direct_baseline(rows, zones, previous, entry, by_score=False, matching=True),
        sofa_greedy=direct_baseline(rows, zones, previous, entry, by_score=True, matching=False),
        sofa_matching=direct_baseline(rows, zones, previous, entry, by_score=True, matching=True),
    )
    original_reference = case["static"]["random_bed_reference"]
    require(methods["random_bed_reference"]["assignment"] == original_reference["assignment"],
            "Seeded random-bed reference differs from the original case.")
    require(methods["random_bed_reference"]["f"] == original_reference["f"],
            "Seeded random-bed reference objectives differ from the original case.")
    weighted = solve_weighted(rows, zones, previous, 0,
                              mismatch_cost=MISMATCH_COST, move_cost=MOVE_COST)
    methods["weighted"] = evaluate_solution(weighted, rows, rows, zones, previous, 0)
    methods["pareto"] = pareto(rows, zones, previous)
    return dict(**state_record(rows, zones, previous), methods=methods)


def frozen_snapshot(rows, first_visible):
    result = []
    for r in rows:
        initial = first_visible[r["pid"]]
        result.append(dict(r, score=initial["score"], W=initial["W"], weight=initial["weight"],
                           score_source_hour=initial["score_source_hour"],
                           score_age_hours=r["clinical_hour"] - initial["score_source_hour"]))
    return result


def fixed_rolling_comparisons(steps, zones):
    result = []
    entry = {}
    first_visible = {}
    for s in steps:
        hour = s["hour"]
        rows = s["rows"]
        previous = s["predecision"]
        new = {r["pid"]: r for r in rows if r["pid"] not in first_visible}
        if hour != 0:
            require(set(new) == set(s["arrivals"]), "Unexpected first-visible patient.")
        entry.update({p: hour for p in new})
        first_visible.update(new)
        frozen = frozen_snapshot(rows, first_visible)
        methods = dict(
            fcfs_matching=direct_baseline(rows, zones, previous, entry, by_score=False, matching=True),
            current_score_greedy=direct_baseline(rows, zones, previous, entry, by_score=True, matching=False),
            current_score_matching=direct_baseline(rows, zones, previous, entry, by_score=True, matching=True),
        )
        frozen_greedy = heuristic(frozen, zones, previous, entry, by_score=True, matching=False)
        methods["frozen_score_greedy"] = evaluate_solution(frozen_greedy, frozen, rows, zones, previous, 0)
        methods["pareto"] = pareto(rows, zones, previous)
        methods["frozen_score_pareto"] = pareto(frozen, zones, previous, current_rows=rows)
        result.append(dict(**state_record(rows, zones, previous), hour=hour,
                           arrivals=s["arrivals"], simulated_departures=s["simulated_departures"],
                           arrival_hours={r["pid"]: entry[r["pid"]] for r in rows},
                           frozen_rows=frozen, methods=methods))
        print(f"Fixed T+{hour}h: current={methods['pareto']['selected']['f']}, "
              f"frozen evaluated={methods['frozen_score_pareto']['selected']['f']}", flush=True)
    return result


def move_sensitivity(fixed, zones):
    result = []
    for s in fixed:
        if s["hour"] not in (4, 8, 12):
            continue
        rows, previous = s["rows"], s["previous"]
        comparisons = {"0": s["methods"]["pareto"]}
        for moves in (1, 2):
            comparisons[str(moves)] = pareto(rows, zones, previous, max_moves=moves)
        highest_f1 = {}
        for limit, comparison in comparisons.items():
            best = min(comparison["front"], key=lambda x: (-x["f"][1], x["f"][4], x["f"][5]))
            moved = sorted(p for p, b in previous.items() if best["assignment"][p] != b)
            highest_f1[limit] = dict(f=best["f"], moved_patients=moved, assignment=best["assignment"])
        require(len({v["f"][1] for v in highest_f1.values()}) == 1,
                "Move budget unexpectedly changed maximum admitted score.")
        require(highest_f1["0"]["f"][4] >= highest_f1["1"]["f"][4] >= highest_f1["2"]["f"][4],
                "Expanded move budget worsened minimum mismatch at maximum score.")
        result.append(dict(**state_record(rows, zones, previous), hour=s["hour"],
                           comparisons=comparisons, highest_f1=highest_f1))
        print(f"Move sensitivity T+{s['hour']}h: "
              f"{[(m, v['f']) for m, v in highest_f1.items()]}", flush=True)
    return result


def unified_rolling(steps, zones, snapshot, all_patients):
    initial = {r["pid"] for r in steps[0]["rows"]}
    pending = all_patients - initial
    waiting, occupied, discharged = set(initial), {}, set()
    rng = random.Random(DEPARTURE_SEED)
    result = []
    for s in steps:
        hour = s["hour"]
        departures = []
        if hour in (4, 8, 12):
            departures = sorted(rng.sample(sorted(occupied), 2))
            for p in departures:
                occupied.pop(p)
                discharged.add(p)
        arrivals = set(s["arrivals"])
        require(arrivals <= pending, "Unexpected repeated arrival in closed-loop execution.")
        pending -= arrivals
        waiting |= arrivals
        previous = dict(occupied)
        rows = snapshot(set(previous) | waiting, hour)
        answer = pareto(rows, zones, previous)
        execution = answer["selected"]
        occupied = dict(execution["assignment"])
        waiting = set(execution["waiting"])
        pools = [set(occupied), waiting, pending, discharged]
        require(set.union(*pools) == all_patients and sum(map(len, pools)) == len(all_patients),
                f"Patient conservation failed at T+{hour}.")
        result.append(dict(**state_record(rows, zones, previous), hour=hour,
                           arrivals=sorted(arrivals), simulated_departures=departures,
                           pareto=answer, executed=execution, occupied=dict(occupied),
                           waiting=sorted(waiting), pending=sorted(pending),
                           discharged_total=sorted(discharged)))
        print(f"Unified T+{hour}h: f={execution['f']}, simulated departures={departures}", flush=True)
    for index, step in enumerate(result):
        validate(step["rows"], zones, step["executed"], step["previous"], 0)
        require(step["occupied"] == step["executed"]["assignment"],
                f"Saved occupancy differs from execution at T+{step['hour']}.")
        pools = [set(step[k]) for k in ("occupied", "waiting", "pending", "discharged_total")]
        require(set.union(*pools) == all_patients and sum(map(len, pools)) == len(all_patients),
                f"Saved patient conservation failed at T+{step['hour']}.")
        if index:
            retained = {p: b for p, b in result[index - 1]["occupied"].items()
                        if p not in step["simulated_departures"]}
            require(step["previous"] == retained,
                    f"Saved consecutive occupancy states differ at T+{step['hour']}.")
    return result


def size_sensitivity(rows, zones, bed_names):
    """Vary designed capacity and sample from the observed 30-person pool."""
    scenarios = []
    zone_order = list(dict.fromkeys(zones.values()))
    for bed_count in (15, 20, 25):
        scenario_zones, scenario_names = zones, bed_names
        if bed_count != len(zones):
            beds_per_zone = bed_count // len(zone_order)
            scenario_zones = {i + 1: zone_order[i // beds_per_zone] for i in range(bed_count)}
            scenario_names = {b: f"D{bed_count}B{b:02}" for b in scenario_zones}
        scenarios.append((f"capacity_{bed_count}", rows, scenario_zones, scenario_names, None))
    for seed in range(42, 47):
        sampled = sorted(random.Random(seed).sample(rows, 20), key=lambda r: r["pid"])
        scenarios.append((f"sample_{seed}", sampled, zones, bed_names, seed))

    results = []
    for name, selected_rows, scenario_zones, scenario_names, seed in scenarios:
        previous = {}
        entry = {r["pid"]: 0 for r in selected_rows}
        methods = dict(
            current_score_greedy=direct_baseline(selected_rows, scenario_zones, previous, entry,
                                                 by_score=True, matching=False),
            current_score_matching=direct_baseline(selected_rows, scenario_zones, previous, entry,
                                                   by_score=True, matching=True),
        )
        weighted = solve_weighted(selected_rows, scenario_zones, previous, 0,
                                  mismatch_cost=MISMATCH_COST, move_cost=MOVE_COST)
        methods["weighted"] = evaluate_solution(weighted, selected_rows, selected_rows,
                                                scenario_zones, previous, 0)
        methods["pareto"] = pareto(selected_rows, scenario_zones, previous)
        parameters = dict(patient_count=len(selected_rows), bed_count=len(scenario_zones),
                          sample_seed=seed, sampled_without_replacement=seed is not None,
                          bed_numbering="original" if scenario_zones == zones else "designed",
                          max_moves=0)
        results.append(dict(**state_record(selected_rows, scenario_zones, previous), name=name,
                            bed_zones=scenario_zones, bed_names=scenario_names,
                            parameters=parameters, parameters_sha256=digest(parameters), methods=methods))
        print(f"Size {name}: {len(selected_rows)} patients, {len(scenario_zones)} beds, "
              f"front points={len(methods['pareto']['front'])}, "
              f"selected={methods['pareto']['selected']['f']}", flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Existing case_30_20_results.json")
    parser.add_argument("--cohort", type=Path, help="Defaults to mixed_cohort.json alongside input")
    parser.add_argument("--output", required=True, type=Path, help="New comparison results JSON")
    args = parser.parse_args()
    cohort_path = args.cohort or args.input.with_name("mixed_cohort.json")
    require(args.output.resolve() not in {args.input.resolve(), cohort_path.resolve()},
            "The output must be distinct from both original input files.")
    input_hashes = dict(case=file_digest(args.input), cohort=file_digest(cohort_path))
    case, zones, bed_names, static_rows, snapshot, all_patients = read_case(args.input, cohort_path)
    params = dict(case_constraints=case["params"], random_bed_seed=RANDOM_BED_SEED,
                  departure_seed=DEPARTURE_SEED, mismatch_cost=MISMATCH_COST, move_cost=MOVE_COST,
                  weighted_objective="maximize admitted W minus 100 per mismatch minus 100 per moved incumbent",
                  weight_units="W=1000+100*score; each penalty equals one point of three-component SOFA",
                  score_components=["coagulation", "liver", "renal"],
                  solver=dict(ortools_version=ortools.__version__, solver_seed=SOLVER_SEED,
                              num_search_workers=1, max_time_seconds_per_stage=MAX_TIME_SECONDS,
                              required_status="OPTIMAL or proven INFEASIBLE",
                              objectives=list(OBJECTIVES)),
                  fcfs_tie_break="simulated arrival hour, then pseudonym",
                  score_tie_break="descending W, simulated arrival hour, then pseudonym",
                  move_budgets=[0, 1, 2],
                  frozen_score="score at first visibility in the simulated queue, including later arrivals",
                  score_evaluation="all methods scored on each state's current snapshot; decision_f preserves decision score",
                  pareto_selection="maximize f1, then minimize f4 and f5 among the highest f1 points",
                  fixed_rolling="all comparisons reuse seven original stored predecision states",
                  unified_rolling="selected decisions propagate forward; arrivals fixed and departures sampled from current occupancy",
                  size_sensitivity=dict(bed_counts=[15, 20, 25], sample_size=20,
                                        sample_seeds=list(range(42, 47)),
                                        population="same original 30-patient case pool",
                                        sample_method="without replacement; samples may overlap",
                                        capacity_design="5 zones of equal capacity"))
    static = static_comparison(case, static_rows, zones)
    print("Static:", [(method, answer["selected"]["f"] if method == "pareto" else answer["f"])
                      for method, answer in static["methods"].items()], flush=True)
    fixed = fixed_rolling_comparisons(case["rolling"], zones)
    moves = move_sensitivity(fixed, zones)
    unified = unified_rolling(case["rolling"], zones, snapshot, all_patients)
    sizes = size_sensitivity(static_rows, zones, bed_names)
    require(input_hashes == dict(case=file_digest(args.input), cohort=file_digest(cohort_path)),
            "Source inputs changed during the experiment.")
    result = dict(schema_version=1,
                  metadata=dict(parameters=params, parameters_sha256=digest(params),
                                source_files=dict(case=args.input.name, cohort=cohort_path.name),
                                source_sha256=input_hashes, inputs_unchanged=True,
                                patient_count=len(all_patients), bed_count=len(zones)),
                  bed_zones=zones, bed_names=bed_names, static=static, fixed_rolling=fixed,
                  move_sensitivity=moves, unified_rolling=unified, size_sensitivity=sizes)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(args.output)
    print(f"Saved {args.output}", flush=True)


if __name__ == "__main__":
    main()
