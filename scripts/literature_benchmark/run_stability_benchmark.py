"""Larger paired simulation of explicitly priority-protected stable ICU allocation."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from functools import partial
import hashlib
import json
from math import ceil
from pathlib import Path
import random
from statistics import mean
from time import perf_counter

import numpy as np

from evaluation import (ZONE_NAMES, check_assignment, evaluate_trace, greedy_policy,
                        scenario_digest, score_at, state_rows)
from exact import _assign_beds, lex_policy
from oreilly import oreilly_policy
from run_experiment import save, load
from stability_model import GuardConfig, GuardedPolicy, priority_cutoff
from vancroonenburg import icu_policy
from wan import wan_front


OUT = Path(__file__).resolve().parents[3] / "output" / "icu_stability_benchmark"
COHORT = OUT / "clinical_cohort.json"
HORIZON = 60  # two-hour steps, 5 days
HIGH = 4  # previous development definition, fixed before new outcomes
LOADS = {"low": .75, "medium": 1.05, "high": 1.40, "surge": 2.40}
DEV_SEEDS = (10101, 10102, 10103, 10104)
TEST_SEEDS = tuple(range(20201, 20209))
ROBUST_SEEDS = tuple(range(30301, 30305))
CONFIGS = {
    "lookahead_exact": GuardConfig(),
    "static_one": GuardConfig(static_allowance=1),
    "budget_005": GuardConfig(regret_bp=50),
    "budget_010": GuardConfig(regret_bp=100),
    "budget_020": GuardConfig(regret_bp=200),
    "budget_030": GuardConfig(regret_bp=300),
    "budget_010_no_forecast": GuardConfig(regret_bp=100, forecast_tie=False),
    "budget_020_no_forecast": GuardConfig(regret_bp=200, forecast_tie=False),
}
BASELINES = ("fcfs", "score_greedy", "current", "oreilly", "vancroonenburg_original", "wan_adapt")
V_COSTS = (4,12,24,36,48,60,84,132)
V_METHODS = tuple("vancroonenburg_original" if c==132 else f"vancroonenburg_c{c}" for c in V_COSTS)
METRICS = ("weighted_wait_h_per_applicant", "mean_wait_h", "p90_wait_h", "high_mean_wait_h",
           "high_p90_wait_h", "high_6h_rate", "admission_rate", "matching_rate", "moves",
           "moves_per_100_patient_days", "moved_patients", "repeat_moves", "high_score_moves",
           "occupancy", "mean_decision_ms", "fallback_count", "priority_loss_steps")
MARGINS = dict(matching_rate=-.01, admission_rate=-.01, high_mean_wait_h=.25,
               weighted_wait_h_per_applicant=.10, move_reduction=.20)


def duration(profile):
    return max(1, ceil(profile["residual_hours"] / 2))


def group(score):
    return "0" if score == 0 else "1-3" if score <= 3 else "4-6" if score <= 6 else "7+"


def prepare():
    collected = load(COHORT)
    profiles = collected["profiles"]
    if len(profiles) < 350 or len({p["profile_id"] for p in profiles}) != len(profiles):
        raise ValueError("Insufficient distinct new subjects")
    ordered = sorted(profiles, key=lambda p: hashlib.sha256(("stability-split-v1:" + p["profile_id"]).encode()).hexdigest())
    cut = len(ordered) // 3
    dev, test = ordered[:cut], ordered[cut:]
    # Empirical conditional mean residual given baseline severity and time in
    # the synthetic ICU. Estimate from development subjects only. A global
    # survivor group is used when the severity stratum has < 10 survivors.
    by_group = {g: [duration(p) for p in dev if group(p["scores"][0]) == g]
                for g in ("0", "1-3", "4-6", "7+")}
    all_durations = [duration(p) for p in dev]
    forecast = {}
    for g, durations in by_group.items():
        values = []
        for spent in range(HORIZON):
            remaining = [d - spent for d in durations if d > spent]
            if len(remaining) < 10:
                remaining = [d - spent for d in all_durations if d > spent]
            values.append(max(1, round(mean(remaining))) if remaining else 1)
        forecast[g] = values
    zone_counts = Counter(p["zone"] for p in dev)
    design = dict(cohort_sha256=hashlib.sha256(COHORT.read_bytes()).hexdigest(),
                  split_rule="SHA256(stability-split-v1: + anonymized profile ID), first 1/3 development",
                  dev_ids=[p["profile_id"] for p in dev], test_ids=[p["profile_id"] for p in test],
                  development_zone_counts=dict(zone_counts), development_group_counts={g:len(v) for g,v in by_group.items()},
                  estimated_mean_duration_steps=mean(all_durations), forecast=forecast,
                  configs={k:asdict(v) for k,v in CONFIGS.items()}, high_threshold=HIGH,
                  load_targets=LOADS, horizon=HORIZON, dev_seeds=DEV_SEEDS, test_seeds=TEST_SEEDS,
                  robustness_seeds=ROBUST_SEEDS, margins=MARGINS,
                  development_revision="The initial three-load development simulation (saved as calibration_pre_surge.json) produced almost no waits. Review also found that its 12-step exposure cap removed all forecast variation. Before any held-out run, added a fourth, 2.4 offered load and removed that cap so the conditional remaining-time forecast varies; repeated development selection with the corrected model and all four loads. Earlier development outputs retained.",
                  selection_rule="Development only: among candidates with mean paired match/admission >= -1pp, high wait <= +.25h, weighted wait <= +.10h and zero failures, choose lowest moves/100 occupied patient-days, then higher match, then name. If none qualify, report no qualified selection and carry lookahead_exact as exploratory.",
                  confirmation_rule="On held-out scenarios paired seed-cluster bootstrap one-sided 95% bounds: match/admission lower >= -1pp; high and weighted waiting upper <= +.25/+0.10h; move rate ratio upper <1, point reduction >=20%; zero priority loss, fallback and hard violations. Margins are prespecified research choices.",
                  wan_budget="Previous Wan-inspired zone-genome NSGA-II, fixed population 50 and 25 generations per decision, no wall-clock cutoff; common feasible domain. Prior paper fixed-strategy and adapted scope unchanged.",
                  demand_scenario="Fresh profiles, no within-scenario duplicate, initial occupancy 50%, 30% arrival burst in first quarter, five-day horizon, realized service rounded up from historical h24 residual, hidden from solvers. Arrival/service times are simulated around real attributes; departure depends on actual simulated admission.",
                  capacity="Main equal five zones; sensitivity development demand-proportional four zones plus 5% ISO general-purpose beds. No individual equipment/isolation rule.")
    return dev, test, design


def capacities(beds, design, layout):
    if layout == "equal":
        return {g:beds//5 for g in ZONE_NAMES}
    # Allocate integer capacity using largest fractional remainder. Preserve
    # at least one bed in each zone; ISO is general capacity in this model.
    iso = max(1, round(.05 * beds))
    others = [g for g in ZONE_NAMES if g != "ISO"]
    counts = design["development_zone_counts"]
    available = beds - iso - len(others)
    total = sum(counts.get(g, 0) for g in others)
    ideal = {g:available * counts.get(g, 0) / total for g in others}
    allocation = {g:1 + int(ideal[g]) for g in others}
    remaining = beds - iso - sum(allocation.values())
    for g in sorted(others, key=lambda g:(-(ideal[g] - int(ideal[g])), g))[:remaining]:
        allocation[g] += 1
    allocation["ISO"] = iso
    return allocation


def make_scenario(pool, design, *, seed, beds, level, layout="equal"):
    rng = random.Random(seed)
    caps = capacities(beds, design, layout)
    zones = {i+1:g for i,g in enumerate(g for g in ZONE_NAMES for _ in range(caps[g]))}
    initial_count = beds // 2
    n_new = max(1, round(LOADS[level]*beds*HORIZON/design["estimated_mean_duration_steps"]))
    if initial_count+n_new > len(pool):
        raise ValueError("Scenario needs more unique profiles than available")
    selected = rng.sample(pool, initial_count+n_new)
    ranks = rng.sample(range(1,len(selected)+1),len(selected))
    patients = {}
    initial_zones = {}
    for i,(p, rank) in enumerate(zip(selected,ranks)):
        pid = f"P{rank:04d}"
        is_old = i < initial_count
        arrival = 0 if is_old else (rng.randrange(HORIZON//4) if rng.random()<.3 else rng.randrange(HORIZON))
        patients[pid] = dict(pid=pid, profile_id=p["profile_id"], rank=rank, zone=p["zone"], scores=p["scores"],
                             arrival=arrival, estimate=design["forecast"][group(p["scores"][0])][0],
                             service_steps=duration(p), incumbent=is_old)
        if is_old:
            initial_zones[pid] = None
    free = Counter(zones.values())
    for pid in sorted(initial_zones):
        pref = patients[pid]["zone"]
        if free[pref]:
            initial_zones[pid] = pref
            free[pref] -= 1
    for pid in sorted(initial_zones):
        if initial_zones[pid] is None:
            target = next(g for g in sorted(free) if free[g])
            initial_zones[pid] = target
            free[target] -= 1
    initial = _assign_beds(initial_zones,zones,{})
    offered = sum(p["service_steps"] for p in patients.values() if not p["incumbent"])/(beds*HORIZON)
    return dict(seed=seed, level=level, layout=layout, zones=zones, patients=patients, initial=initial,
                horizon=HORIZON, step_hours=2, offered_load=offered, application_count=n_new,
                move_budget=max(2,beds//10))


def pressure_for(scenario, design):
    caps = Counter(scenario["zones"].values())
    counts = design["development_zone_counts"]
    return {g:min(500,round(100*counts.get(g,0)*len(scenario["zones"])/(sum(counts.values())*caps[g]))) for g in caps}


def policy_for(name, scenario, design):
    if name in ("pressure_queue", "pressure_90"):
        from pressure_model import PressureGuardedPolicy
        return PressureGuardedPolicy(CONFIGS["budget_010"], pressure_for(scenario,design),name)
    if name in CONFIGS:
        return GuardedPolicy(CONFIGS[name], pressure_for(scenario, design))
    if name.endswith("_ablation"):
        parent = name.removesuffix("_ablation")
        return GuardedPolicy(GuardConfig(**{**asdict(CONFIGS[parent]), "forecast_tie":False}), pressure_for(scenario, design))
    if name == "fcfs":
        return partial(greedy_policy,by_score=False)
    if name == "score_greedy":
        return greedy_policy
    if name == "current":
        return lex_policy
    if name == "oreilly":
        return oreilly_policy
    if name.startswith("vancroonenburg"):
        cost = 132 if name=="vancroonenburg_original" else int(name.removeprefix("vancroonenburg_c"))
        return partial(icu_policy,transfer_cost_steps=cost)
    if name == "wan_adapt":
        ticks = iter(range(scenario["horizon"]))
        def policy(rows,zones,previous,max_moves):
            solved = wan_front(rows,zones,previous,max_moves,seed=scenario["seed"]*137+next(ticks),
                               population=50,generations=25,variant="wan")
            return solved["selected"]["assignment"]
        return policy
    raise ValueError(name)


def trajectory(scenario, name, design):
    policy = policy_for(name,scenario,design)
    zones, patients, M = scenario["zones"], scenario["patients"], scenario["move_budget"]
    previous = dict(scenario["initial"])
    admitted = {p:0 for p in previous}
    trace = []
    moved = Counter()
    high_moves = losses = 0
    for t in range(scenario["horizon"]):
        departures = sorted(p for p in previous if admitted[p]+patients[p]["service_steps"]<=t)
        previous = {p:b for p,b in previous.items() if p not in departures}
        rows = state_rows(scenario,t,previous,admitted)
        # Use the shared development-only conditional residual forecast. No
        # profile ID, realized duration, future score, or future arrival is passed.
        for r in rows:
            p = r["pid"]
            spent = t-admitted[p] if p in previous else 0
            r["remaining_est_steps"] = design["forecast"][group(patients[p]["scores"][0])][spent]
        _,_,_,best = priority_cutoff(rows,zones,previous)
        start = perf_counter()
        fallback = None
        try:
            assignment = policy(rows,zones,previous,M)
        except RuntimeError as error:
            # Keep explicit failures in the results; qualified methods must have none.
            fallback = str(error)
            assignment = greedy_policy(rows,zones,previous,M)
        elapsed = perf_counter()-start
        f = check_assignment(rows,zones,previous,M,assignment)
        loss = best-f[1]
        losses += int(loss>0)
        changes = [p for p,b in previous.items() if assignment[p]!=b]
        moved.update(changes)
        high_moves += sum(score_at(patients[p],t)>=HIGH for p in changes)
        new = sorted(set(assignment)-set(previous))
        for p in new:
            if p in admitted:
                raise AssertionError("Readmission of an already admitted subject")
            admitted[p] = t
        trace.append(dict(t=t,assignment=assignment,f=f,new=new,departures=departures,
                          fallback=fallback,runtime_seconds=elapsed,priority_loss=loss,
                          guard=policy.last_audit if isinstance(policy,GuardedPolicy) and fallback is None else None))
        previous = assignment
    metrics = evaluate_trace(scenario,trace,M,HIGH)
    metrics.update(repeat_moves=sum(max(0,c-1) for c in moved.values()), high_score_moves=high_moves,
                   priority_loss_steps=losses)
    return dict(method=name, metrics=metrics, trace=trace)


def one_job(job):
    sid,scenario,methods,design = job
    started = perf_counter()
    runs = [dict(scenario=sid,**trajectory(scenario,name,design)) for name in methods]
    return sid, runs, perf_counter()-started


def summarize(runs):
    grouped = {}
    for r in runs:
        grouped.setdefault(r["method"],[]).append(r["metrics"])
    return {method:{**{k:mean(m[k] for m in ms if m[k] is not None) if any(m[k] is not None for m in ms) else None
                       for k in METRICS},"n":len(ms)} for method,ms in grouped.items()}


def run_stage(pool,design,stage,methods,beds_values,seeds,layout,workers):
    scenarios = []
    jobs = []
    for beds in beds_values:
        for level in LOADS:
            for seed in seeds:
                s = make_scenario(pool,design,seed=seed,beds=beds,level=level,layout=layout)
                sid = f"{layout}-{beds}-{level}-{seed}"
                scenarios.append(dict(id=sid,sha256=scenario_digest(s),scenario=s))
                jobs.append((sid,s,methods,design))
    # Retain per-scenario progress during the longer experiments. A restart
    # resumes only if the exact scenario hashes, method list and code match.
    checkpoint = OUT/f"{stage}_checkpoint.jsonl"
    code_names = ["run_stability_benchmark.py","stability_model.py","evaluation.py","exact.py","oreilly.py","vancroonenburg.py","wan.py"]
    if stage.startswith("pressure_"):
        code_names.append("pressure_model.py")
    manifest = dict(scenarios={s["id"]:s["sha256"] for s in scenarios},methods=list(methods),
                    code_hashes={name:hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                                 for name in code_names})
    done = {}
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            if json.loads(next(stream))!=manifest:
                raise RuntimeError(f"Checkpoint belongs to different experiment: {checkpoint}")
            for line in stream:
                if line.strip():
                    rec = json.loads(line)
                    done[rec["id"]] = rec["runs"]
    else:
        with checkpoint.open("w",encoding="utf-8") as stream:
            stream.write(json.dumps(manifest,ensure_ascii=False)+"\n")
    remaining = [job for job in jobs if job[0] not in done]
    start = perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream:
        def record(sid,results,elapsed):
            done[sid] = results
            stream.write(json.dumps(dict(id=sid,runs=results),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n")
            stream.flush()
            print(f"{stage} {len(done)}/{len(jobs)} {sid}: {elapsed:.1f}s, total {perf_counter()-start:.1f}s",flush=True)
        if workers == 1:
            for sid,results,elapsed in map(one_job,remaining):
                record(sid,results,elapsed)
        else:
            with ProcessPoolExecutor(max_workers=workers) as pool_executor:
                futures = [pool_executor.submit(one_job,job) for job in remaining]
                for future in as_completed(futures):
                    record(*future.result())
    runs = [r for sid,*_ in jobs for r in done[sid]]
    result = dict(stage=stage,methods=list(methods),scenarios=scenarios,runs=runs,
                  summary=summarize(runs),runtime_seconds=perf_counter()-start)
    save(OUT/f"{stage}.json",result)
    try:
        checkpoint.unlink()
    except PermissionError:
        # Final result has already been saved atomically. A transient sync
        # lock on the checkpoint must not invalidate completed computations.
        print(f"Final output saved; checkpoint cleanup deferred: {checkpoint}",flush=True)
    for method,m in result["summary"].items():
        print(f"{method:30s} Wwait={m['weighted_wait_h_per_applicant']:.3f} high={m['high_mean_wait_h']:.3f} "
              f"admit={100*m['admission_rate']:.2f}% match={100*m['matching_rate']:.2f}% "
              f"moves/100d={m['moves_per_100_patient_days']:.2f} moves={m['moves']:.2f} loss_steps={m['priority_loss_steps']:.2f}",flush=True)
    return result


def select(calibration):
    summary = calibration["summary"]
    baseline = summary["current"]
    qualified = []
    for name in CONFIGS:
        candidate = summary[name]
        if (candidate["fallback_count"] == 0 and candidate["priority_loss_steps"] == 0
                and candidate["matching_rate"] - baseline["matching_rate"] >= MARGINS["matching_rate"]
                and candidate["admission_rate"] - baseline["admission_rate"] >= MARGINS["admission_rate"]
                and candidate["high_mean_wait_h"] - baseline["high_mean_wait_h"] <= MARGINS["high_mean_wait_h"]
                and candidate["weighted_wait_h_per_applicant"] - baseline["weighted_wait_h_per_applicant"] <= MARGINS["weighted_wait_h_per_applicant"]):
            qualified.append(name)
    chosen = min(qualified,key=lambda n:(summary[n]["moves_per_100_patient_days"],-summary[n]["matching_rate"],n)) if qualified else "lookahead_exact"
    return dict(chosen=chosen,qualified=qualified,qualified_selection=bool(qualified),config=asdict(CONFIGS[chosen]))


def select_comparator(calibration, comparator_calibration):
    baseline = calibration["summary"]["current"]
    candidates = comparator_calibration["summary"]
    qualified = []
    for name in V_METHODS:
        m = candidates[name]
        if (m["fallback_count"]==0 and m["priority_loss_steps"]==0
                and m["matching_rate"]-baseline["matching_rate"]>=MARGINS["matching_rate"]
                and m["admission_rate"]-baseline["admission_rate"]>=MARGINS["admission_rate"]
                and m["high_mean_wait_h"]-baseline["high_mean_wait_h"]<=MARGINS["high_mean_wait_h"]
                and m["weighted_wait_h_per_applicant"]-baseline["weighted_wait_h_per_applicant"]<=MARGINS["weighted_wait_h_per_applicant"]):
            qualified.append(name)
    chosen = min(qualified,key=lambda n:(candidates[n]["moves_per_100_patient_days"],-candidates[n]["matching_rate"],V_METHODS.index(n))) if qualified else "vancroonenburg_original"
    return dict(chosen=chosen,qualified=qualified,qualified_selection=bool(qualified),cost_steps=V_COSTS[V_METHODS.index(chosen)])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage",choices=("calibration","comparator_calibration","held_out","robustness"))
    parser.add_argument("--workers",type=int,default=2)
    args = parser.parse_args()
    dev,test,design = prepare()
    if args.stage == "calibration":
        save(OUT/"protocol.json",design)
        result = run_stage(dev,design,"calibration",("current",*CONFIGS),[40],DEV_SEEDS,"equal",args.workers)
        selection = select(result)
        save(OUT/"selection.json",selection)
        print("Frozen selection:",selection,flush=True)
        return
    previous_design = load(OUT/"protocol.json")
    if json.dumps(design,sort_keys=True) != json.dumps(previous_design,sort_keys=True):
        raise RuntimeError("Frozen design changed")
    if args.stage == "comparator_calibration":
        save(OUT/"comparator_protocol.json",dict(cost_steps=V_COSTS,methods=V_METHODS,rule="Same development scenarios and mean noninferiority margins as new model; among qualifying costs minimize moves/100 occupied days, then maximize matching, then lower cost. If none qualify, use mapped original 132 and flag.",reason="Retune the published adapter on the new longer historical residual duration distribution, prior small synthetic experiments used 4. Prespecified before held-out comparison."))
        result = run_stage(dev,design,"comparator_calibration",V_METHODS,[40],DEV_SEEDS,"equal",args.workers)
        v_selection = select_comparator(load(OUT/"calibration.json"),result)
        save(OUT/"comparator_selection.json",v_selection)
        print("Frozen comparator selection:",v_selection,flush=True)
        return
    selection = load(OUT/"selection.json")
    chosen = selection["chosen"]
    counterpart = chosen.removesuffix("_no_forecast") if not CONFIGS[chosen].forecast_tie else chosen+"_ablation"
    v_selected = load(OUT/"comparator_selection.json")["chosen"]
    # Include the already-calibrated tighter budget as a prespecified sensitivity
    # arm, without changing the primary development-selected model.
    methods = list(dict.fromkeys((*BASELINES,v_selected,chosen,"lookahead_exact","budget_005",counterpart)))
    test_plan = dict(primary=chosen,methods=methods,comparator=v_selected,
                     sensitivity="Always include development-tested 0.5% matching budget, zero-regret model and the forecast tie ablation. Primary decision remains frozen before any held-out runs.")
    if args.stage == "held_out":
        save(OUT/"test_plan.json",test_plan)
        run_stage(test,design,"held_out",methods,[40,80],TEST_SEEDS,"equal",args.workers)
    else:
        if load(OUT/"test_plan.json")!=test_plan:
            raise RuntimeError("Held-out method plan changed")
        run_stage(test,design,"robustness",methods,[80],ROBUST_SEEDS,"proportional",args.workers)


if __name__ == "__main__":
    main()
