"""Audit multistage runs without trusting saved budget, outcome or frontier fields.

Every observed state gets a fresh pressure reference (except literature
adapters), and each admissible mismatch level is checked. A fixed subsample
also uses an independent patient-level CP formulation and reruns the sampled
decision after deleting unrevealed arrivals and perturbing hidden outcomes.
No stage execution or parameter selection happens in this module.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from hashlib import file_digest
import json
from math import isfinite
from pathlib import Path
from statistics import mean
from time import perf_counter

import numpy as np

from evaluation import check_assignment, evaluate_trace, score_at, state_rows
from multistage_forecast import load_training_forecast, sample_paths
from multistage_policy import MultistagePolicy, visible_features
from pressure_exact import GuardedPolicy, PressureGuardedPolicy
from run_multistage import (BASE, DEV, LITERATURE_CONFIGS, MARGINS, MOVE_TARGET, OUT,
                            PRIOR_WAIT, RULES, SPECS, TEST, WAIT_TARGET, chosen_config,
                            code_hashes, load, methods_for, records_for, restore, save,
                            selection_point, sha, summary)
from run_stability_benchmark import CONFIGS, HIGH, group, pressure_for
from run_waiting_extension import fill as prior_features, policy_for as prior_policy
from stability_model import (GuardConfig, GuardedPolicy as IndividualCP,
                             locked_min_mismatch, priority_cutoff)
from verify_experiment import close, direct_totals, require
from verify_tie_optimization import states


REPLAY_TICKS = (8, 25, 45, 59)
FLAGS = ("changed", "budget_changed", "forecast_evaluated", "fallback", "optimal", "feasible")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def normalized(value):
    return json.loads(json.dumps(value, allow_nan=False))


def verify_protocol(stage, d, model):
    plan = load(OUT / "experiment_protocol.json")
    specs = {name: dict(beds=b, seeds=s, layout=l, loads=v) for name, (b, s, l, v) in SPECS.items()}
    require(plan["stages"] == normalized(specs) and plan["design"] == normalized(d)
            and plan["methods"] == {n: asdict(c) for n, c in RULES.items()}
            and plan["training"] == model.training and plan["source_sha256"] == code_hashes()
            and plan["margins"] == MARGINS and plan["wait_reduction_target"] == WAIT_TARGET
            and plan["move_reduction_target"] == MOVE_TARGET, "Frozen experiment differs")
    require(sha(DEV) == plan["development_cohort_sha256"]
            and digest(TEST) == plan["sealed_heldout_sha256"], "Cohort hash differs")
    dev = stage in ("development", "literature_development")
    lit = stage.startswith("literature")
    protocol_hash = sha(OUT / "experiment_protocol.json")
    if lit:
        lp = load(OUT / "literature_protocol.json")
        require(lp["primary_protocol_sha256"] == protocol_hash
                and lp["configurations"] == LITERATURE_CONFIGS and lp["time_limit_seconds"] == .2
                and lp["source_sha256"] == sha(Path(__file__).with_name("multistage_literature.py")),
                "Literature protocol differs")
    if not dev:
        # Check the validated development artifact and the resulting choice
        # before parsing any clinical record from the sixth cohort.
        validation = load(OUT / "development_validation.json")
        require(validation["status"] == "passed" and validation["protocol_sha256"] == protocol_hash
                and validation["result_sha256"] == digest(OUT / "development.json")
                and validation["selection_recomputed"] == load(OUT / "selection.json"),
                "Development selection not reproduced")
    if stage == "literature":
        val = load(OUT / "literature_development_validation.json")
        require(val["status"] == "passed" and val["result_sha256"] == digest(OUT / "literature_development.json")
                and val["literature_protocol_sha256"] == sha(OUT / "literature_protocol.json"),
                "Unverified literature calibration")
        audit_literature_selection(d)
    cohort = load(DEV if dev else TEST)
    meta, profiles = cohort["metadata"], cohort["profiles"]
    chain = [r["sha256"] for r in model.training["cohorts"]] + ([] if dev else [sha(DEV)])
    require(meta["candidate_subject_offset"] == (11500 if dev else 14500)
            and meta["candidate_subject_limit"] == 3000
            and [v["sha256"] for v in meta["prior_cohorts"]] == chain
            and all(v["profiles_reconstructed_exactly"] and not v["fresh_candidate_subject_overlap_count"]
                    for v in meta["prior_cohorts"])
            and all(meta["validation"].values()) and all(meta[k] == 0 for k in (
                "fresh_candidate_overlap_with_prior_candidates", "fresh_complete_overlap_with_prior_candidates",
                "fresh_complete_overlap_with_prior_complete", "fresh_candidate_overlap_with_original_exclusions"))
            and len(profiles) == meta["counts"]["complete_unique_subjects"] == len({p["profile_id"] for p in profiles}),
            "Cohort history or recorded non-overlap differs")
    return dict(protocol_sha256=protocol_hash, source_sha256=code_hashes(),
                selection_sha256=None if dev else sha(OUT / "selection.json"),
                literature_protocol_sha256=sha(OUT / "literature_protocol.json") if lit else None,
                literature_selection_sha256=sha(OUT / "literature_selection.json") if stage == "literature" else None,
                scenarios={r["id"]: r["sha256"] for r in records_for(profiles, d, stage)},
                methods=list(methods_for(stage)))


def audit_literature_selection(d):
    from run_multistage import run_trajectory
    data = load(OUT / "literature_development.json")
    selected = load(OUT / "literature_selection.json")
    baseline = [run_trajectory(BASE, s, d) for s in restore(data).values()]
    scores = summary(data["runs"] + baseline)
    for name, row in scores.items():
        for k, v in row.items():
            if k != "mean_decision_ms":
                close(v, selected["summary"][name][k])
    b = scores[BASE]
    winners = {}
    for label in ("vanc", "hifo"):
        options = {}
        for name, cfg in LITERATURE_CONFIGS.items():
            if cfg["mode"] != label:
                continue
            a = scores[name]
            safe = (a["matching_rate"] - b["matching_rate"] >= MARGINS["matching"]
                    and a["admission_rate"] - b["admission_rate"] >= MARGINS["admission"]
                    and a["high_mean_wait_h"] - b["high_mean_wait_h"] <= MARGINS["high_wait"])
            cost = (2*a["weighted_wait_h_per_applicant"] + a["moves_per_100_patient_days"]/10
                    + 100*(1-a["matching_rate"]))
            require(selected["point_checks"][label][name] == dict(safe=safe, ranking_cost=cost),
                    "Literature ranking changed")
            options[name] = (not safe, cost, name)
        winners[label] = min(options, key=options.get)
    require(winners == selected["chosen"], "Literature selection changed")


def check_metrics(s, run):
    trace, m = run["trace"], run["metrics"]
    rebuilt = evaluate_trace(s, trace, s["move_budget"], HIGH)
    for k, v in rebuilt.items():
        if isinstance(v, (float, int)) or v is None:
            close(v, m[k])
        else:
            for i, x in (v.items() if isinstance(v, dict) else enumerate(v)):
                close(x, m[k][i])
    direct_totals(s, trace, m, HIGH)
    require(m["fallback_count"] == 0, "Unresolved simulator decision")
    # Recount actual waiting states and admissions without relying on add_metrics.
    patients, dt = s["patients"], s["step_hours"]
    waiting = Counter({p: 0 for p, r in patients.items() if not r["incumbent"]})
    moves = Counter()
    prev = s["initial"]
    high_moves = dynamic = low_admits = 0
    for step in trace:
        t, assignment = step["t"], step["assignment"]
        for p, b in prev.items():
            if p in assignment and assignment[p] != b:
                moves[p] += 1
                high_moves += score_at(patients[p], t) >= HIGH
        prev = assignment
        for p in step["new"]:
            low_admits += max(patients[p]["scores"][0], score_at(patients[p], t)) < HIGH
        # An individual is waiting from arrival up to the first admission.
        for p in step["new"]:
            waiting[p] = dt * (t - patients[p]["arrival"])
    admitted = {p for step in trace for p in step["new"]}
    for p in waiting:
        r = patients[p]
        if p not in admitted:
            waiting[p] = dt * (s["horizon"] - r["arrival"])
        dynamic += dt * sum(z >= HIGH for z in r["scores"][:waiting[p]//dt])
        dynamic += dt * max(0, waiting[p]//dt - len(r["scores"])) * (r["scores"][-1] >= HIGH)
    low = [w for p, w in waiting.items() if patients[p]["scores"][0] < HIGH]
    loss = sum(step["priority_loss"] for step in trace)/100
    extra = dict(repeat_moves=sum(n-1 for n in moves.values()), high_score_moves=high_moves,
                 dynamic_high_wait_h_per_applicant=dynamic/len(waiting), max_wait_h=max(waiting.values()),
                 low_p90_wait_h=float(np.quantile(low, .9)) if low else None, low_admissions=low_admits,
                 priority_loss_score=loss, priority_loss_steps=sum(step["priority_loss"] > 0 for step in trace),
                 score_loss_per_100_low_admissions=100*loss/low_admits if low_admits else 0.)
    for flag in FLAGS:
        extra[flag+"_steps"] = sum(bool(step["solver_stats"].get(flag)) for step in trace)
    if run["method"] in LITERATURE_CONFIGS:
        extra.update(severe_violations=None, reference_improvements=None)
    else:
        extra.update(severe_violations=0, reference_improvements=sum(
            step["guard"].get("waiting_cost", 0) < step["guard"].get("ref_waiting_cost", 0) for step in trace))
    if run["method"] == PRIOR_WAIT:
        extra.update(severe_replacements=0, solver_mean_ms=1000*mean(step["solver_seconds"] for step in trace))
    for k, v in extra.items():
        close(v, m[k])


def audit_literature_step(name, step, best, counts):
    cfg, stats = LITERATURE_CONFIGS[name], step["solver_stats"]
    require(step["guard"] is None and stats["priority_optimum"] == best and stats["mode"] == cfg["mode"]
            and stats["move_cost"] == cfg["move_cost"] and stats["paths"] == cfg["samples"],
            "Literature configuration or priority changed")
    status = stats["status"]
    flags = (stats["optimal"], stats["feasible"], stats["fallback"])
    require(status in ("OPTIMAL", "FEASIBLE", "UNKNOWN")
            and flags == (status == "OPTIMAL", status == "FEASIBLE", status == "UNKNOWN"),
            "Incorrect literature solver status")
    if status == "UNKNOWN":
        require(stats["objective"] is stats["bound"] is None and step["f"][5] == 0,
                "Unsolved literature step reported an incumbent or moved a patient")
    else:
        require(isfinite(stats["objective"]) and isfinite(stats["bound"])
                and stats["bound"] <= stats["objective"] + 1e-7, "Invalid solver bound")
        if status == "OPTIMAL":
            close(stats["bound"], stats["objective"])
    counts[status] += 1


def audit_forecast(stats, cfg, same, delta, points):
    n, i = stats["candidates"], stats["chosen"]
    lo = len(points) if cfg.full_frontier else 1
    require(lo <= n <= lo*(cfg.variants+1) and 0 <= i < n and (i == 0) == same
            and stats["changed"] == (not same) and stats["budget_changed"] == (delta != points[0]["regret"])
            and stats["forecast_evaluated"] == (n > 1), "Candidate log inconsistent")
    if not cfg.full_frontier:
        require(delta == points[0]["regret"], "Same-point control changed frontier point")
    if i < lo:
        require(delta == points[i]["regret"], "Selected anchor index differs")
    ref, chosen = stats["expected_reference"], stats["expected_chosen"]
    if n == 1:
        require(ref is chosen is None, "Unevaluated root has reported forecast")
        return
    for v in (ref, chosen):
        require(all(isfinite(x) and x >= 0 for x in v.values()), "Invalid expected cost")
        close(v["queue_value"], v["weighted_wait"] + v["terminal_wait"])
        close(v["mismatch_rate"], v["mismatch"]/v["occupied"] if v["occupied"] else 0.)
    if same:
        require(ref == chosen, "Reference retained but value differs")
        return
    eps = 1e-8
    require(all(chosen[k] <= ref[k]+eps for k in ("queue_value", "moves", "initial_high_wait", "current_high_wait"))
            and chosen["mismatch_rate"] <= ref["mismatch_rate"]+.0025+eps
            and chosen["new_admissions"] >= ref["new_admissions"]-eps, "Predicted safeguard violated")

    def order(v):
        w, r, d = v["queue_value"], v["moves"], v["mismatch_rate"]
        return {"wait": (w, r, d), "moves": (r, w, d), "balanced": (w+2*r, d, r)}[cfg.primary]
    require(order(chosen) < order(ref), "Changed on forecast tie or deterioration")


def frontier(rows, zones, prev, M, pressure, ref, rf, sample, counts):
    # Sweep every feasible budget, including interior levels skipped by the
    # production jump algorithm. Above D0 the optimum stays at zero moves.
    dstar = ref["minimum_mismatch"]
    upper = ref["mismatch_upper"] - dstar
    points = []
    for cap in range(upper, -1, -1):
        if sample or cap < upper:
            solver = (IndividualCP if sample else GuardedPolicy)(GuardConfig(static_allowance=cap), pressure)
            plan = solver(rows, zones, prev, M)
            f = check_assignment(rows, zones, prev, M, plan)
            require(solver.last_audit["minimum_mismatch"] == dstar, "Static D* mismatch")
            if sample:
                counts["individual_cp_solves"] += 1
        else:
            f = rf
        point = dict(R=f[5], D=f[4], regret=f[4]-dstar)
        if cap == upper:
            require((f[5], f[4]) == (rf[5], rf[4]), "Reference not on first frontier point")
        if not points or point != points[-1]:
            require(not points or (points[-1]["R"] < f[5] and points[-1]["D"] > f[4]),
                    "Dominated frontier point")
            points.append(point)
    require(points[-1]["regret"] == 0, "Incomplete frontier")
    counts["frontier_states"] += 1
    counts["frontier_points"] += len(points)
    return points


def hidden_replay(s, d, model, rows, prev, admitted, t, arrivals, cfg):
    mutated = {}
    for p, r in s["patients"].items():
        if r["arrival"] > t:
            continue
        n = t-r["arrival"]+1
        scores = r["scores"][:n] + [(v+1) % 13 for v in r["scores"][n:]]
        mutated[p] = dict(r, scores=scores, service_steps=r["service_steps"]+1000)
    other = state_rows(dict(s, patients=mutated), t, prev, admitted)
    visible_features(other, mutated, d, admitted, prev, t)
    require(other == rows, "Hidden outcome changed the root state")
    def worlds(visible):
        return sample_paths(visible, prev, admitted, t, arrivals, cfg["horizon"], cfg["samples"],
                            (s["seed"]*1000003+t*9176+479) % 2**32, model, beds=len(s["zones"]))
    require(worlds(other) == worlds(rows), "Hidden outcome changed a forecast")
    return other


def audit_run(s, run, d, model, wait_model, first_seed, counts):
    check_metrics(s, run)
    name = run["method"]
    zones, M, pressure = s["zones"], s["move_budget"], pressure_for(s, d)
    lit, prior = name in LITERATURE_CONFIGS, name == PRIOR_WAIT
    cfg = None if lit or prior or name == BASE else chosen_config(name)
    arrivals = []
    total_low = total_loss = 0
    for t, rows, prev, admitted, _, occupied, regret, step in states(s, run):
        counts["decisions"] += 1
        sample = t in REPLAY_TICKS and s["seed"] == first_seed
        if prior:
            prior_features(rows, s, d, wait_model, name, prev, admitted, t, arrivals)
        else:
            visible_features(rows, s["patients"], d, admitted, prev, t)
            arrivals.append(sum(r["arrival"] == t and r["pid"] not in prev for r in rows))
        byid = {r["pid"]: r for r in rows}
        assignment, a = step["assignment"], step["guard"]
        f = check_assignment(rows, zones, prev, M, assignment)
        k, required, eligible, best = priority_cutoff(rows, zones, prev)
        require(step["f"] == f and best-f[1] == step["priority_loss"] and (prior or best == f[1]),
                "Physical objectives or strict priority differ")
        if sample and (cfg or lit):
            other = hidden_replay(s, d, model, rows, prev, admitted, t, arrivals,
                                  asdict(cfg) if cfg else LITERATURE_CONFIGS[name])
            counts["hidden_future_checks"] += 1
        if lit:
            audit_literature_step(name, step, best, counts)
            continue
        baseline = PressureGuardedPolicy(CONFIGS["budget_010"], pressure, "pressure_queue")
        baseline.total_occupied, baseline.total_regret = occupied, regret
        reference = baseline(rows, zones, prev, M)
        rf = check_assignment(rows, zones, prev, M, reference)
        b = baseline.last_audit
        counts["same_state_references"] += 1
        d0 = locked_min_mismatch(rows, zones, prev, k, required, eligible)
        n = len(assignment)
        limit = (occupied+n)//100
        protected = len(rows) > len(zones)
        allowance = 0 if protected else min(limit-regret, (n+39)//40)
        star = b["minimum_mismatch"]
        delta = max(0, f[4]-star)
        h = sum(max(1, byid[p]["remaining_est_steps"])*(100+pressure[zones[bed]])
                for p, bed in assignment.items() if byid[p]["zone"] != zones[bed])
        expected = dict(priority_optimum=best, locked_mismatch=d0, minimum_mismatch=star,
                        mismatch_upper=min(d0, star+allowance), allowance=allowance,
                        pressure_protected=protected, cumulative_occupied=occupied+n,
                        cumulative_limit=limit, regret=delta, cumulative_regret=regret+delta, forecast_cost=h)
        require(all(a[k] == v for k, v in expected.items()) and 0 <= delta <= allowance
                and f[4] <= d0 and regret+delta <= limit, "Budget or exposure differs")
        counts["protected_steps"] += int(protected)
        counts["positive_regret"] += int(delta > 0)
        if name == BASE:
            require(assignment == reference and a == b, "Base decision differs")
            continue
        if prior:
            pending = set(byid)-set(prev)
            severe = {p for p in pending if max(byid[p]["score"], byid[p]["initial_score"]) >= HIGH}
            low = pending-severe
            new, old = set(assignment)-set(prev), set(reference)-set(prev)
            num = len(low & old)
            raw_loss = best-f[1]
            cap = (min(1, num, (total_low+num)//4-total_loss)
                   if all(byid[p]["score"] < HIGH for p in pending-old) else 0)
            require(new & severe == old & severe and a["severe_equal"] and len(low & new) == num
                    and f[4] <= rf[4] == a["ref_mismatch"] and f[5] <= rf[5] == a["ref_moves"]
                    and raw_loss % 100 == 0 and 0 <= raw_loss//100 <= cap == a["loss_cap"],
                    "Prior waiting control violated its bounded-loss safeguards")
            if num:
                cutoff = min(byid[p]["score"] for p in low & old)
                require(all(byid[p]["score"] >= cutoff-1 for p in low & new), "Prior cutoff exceeded")
            floor = min((byid[p]["score"] for p in new), default=13)
            require(not any(byid[p]["wait_steps"] >= 6 and byid[p]["score"] > floor for p in low-new),
                    "Prior ordinary age protection failed")
            costs = [sum(byid[p]["waiting_cost"] for p in ids) for ids in (new, old)]
            require(costs[0] <= costs[1] and costs == [a["waiting_cost"], a["ref_waiting_cost"]]
                    and (costs[0] == costs[1]) == (assignment == reference), "Prior waiting objective differs")
            if sample:
                policy = prior_policy(name, s, d)
                policy.total_occupied, policy.total_regret = occupied, regret
                policy.total_low_admitted, policy.total_score_loss = total_low, total_loss
                require(policy(rows, zones, prev, M) == assignment and policy.last_audit == a, "Prior replay failed")
                counts["prior_replays"] += 1
            total_low += num
            total_loss += raw_loss//100
            require(a["total_low_admitted"] == total_low and a["total_score_loss"] == total_loss,
                    "Prior cumulative score loss differs")
            counts["priority_loss_steps"] += int(raw_loss > 0)
            continue
        points = frontier(rows, zones, prev, M, pressure, b, rf, sample, counts)
        require(a["frontier"] == points and dict(R=f[5], D=f[4], regret=delta) in points
                and a["n"] == n and a["credit"] == occupied+n-100*(regret+delta)
                and (a["ref_D"], a["ref_R"], a["ref_regret"]) == (rf[4], rf[5], rf[4]-star),
                "Selected point or frontier differs")
        stats = step["solver_stats"]
        audit_forecast(stats, cfg, assignment == reference, delta, points)
        for flag in FLAGS[:3]:
            counts[flag+"_steps"] += int(stats[flag])
        if sample:
            policy = MultistagePolicy(cfg, pressure, d, model, s["seed"])
            policy.total_occupied, policy.total_regret = occupied, regret
            replayed = policy.decide(other, zones, prev, M, admitted, t, arrivals)
            require(replayed == assignment and policy.last_audit == a
                    and all(policy.last_stats[k] == v for k, v in stats.items() if k != "duration_seconds"),
                    "Sampled decision or common-world forecast differs")
            counts["decision_replays"] += 1
            counts["changed_replays"] += int(stats["changed"])
    counts["trajectories"] += 1


def audit_stage(stage, d):
    start = perf_counter()
    model = load_training_forecast()
    manifest = verify_protocol(stage, d, model)
    path = OUT / f"{stage}.json"
    result = load(path)
    require(result["stage"] == stage and result["manifest"] == manifest
            and result["methods"] == manifest["methods"], "Manifest differs")
    scenarios = restore(result)
    require(len(scenarios) == len(result["scenarios"])
            and {r["id"]: r["sha256"] for r in result["scenarios"]} == manifest["scenarios"],
            "Scenario grid or digest differs")
    for s in scenarios.values():
        require(len({r["profile_id"] for r in s["patients"].values()}) == len(s["patients"]),
                "Repeated subject within scenario")
    methods = result["methods"]
    expected = {(sid, name) for sid in scenarios for name in methods}
    require(len(result["runs"]) == len(expected)
            and {(r["scenario"], r["method"]) for r in result["runs"]} == expected, "Unpaired grid")
    counts = {name: Counter() for name in methods}
    wait_model = load(DEV.parent/"protocol.json")["forecast"] if PRIOR_WAIT in methods else None
    first_seed = min(s["seed"] for s in scenarios.values())
    for r in result["runs"]:
        name, sid = r["method"], r["scenario"]
        try:
            audit_run(scenarios[sid], r, d, model, wait_model, first_seed, counts[name])
        except Exception as error:
            raise AssertionError(f"{stage} {sid} {name}: {error}") from error
    require(summary(result["runs"]) == result["summary"], "Aggregate summary differs")
    total = sum(counts.values(), Counter())
    report = dict(status="passed", stage=stage, scenarios=len(scenarios), **total, by_method=counts,
                  result_sha256=digest(path), verifier_sha256=sha(Path(__file__)),
                  protocol_sha256=manifest["protocol_sha256"], literature_protocol_sha256=manifest["literature_protocol_sha256"],
                  selection_sha256=manifest["selection_sha256"], literature_selection_sha256=manifest["literature_selection_sha256"],
                  replay_seed=first_seed, replay_ticks=list(REPLAY_TICKS), audit_seconds=perf_counter()-start)
    if stage == "development":
        report["selection_recomputed"] = selection_point(result, scenarios)
    save(OUT / f"{stage}_validation.json", report)
    print("Verified", stage, len(scenarios), "scenarios", dict(total), flush=True)
    return result, scenarios
