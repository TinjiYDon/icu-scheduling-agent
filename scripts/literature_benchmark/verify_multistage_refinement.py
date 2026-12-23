"""Replay the sixth-pool development and sealed seventh-pool evaluation.

No tuning, cohort generation or result generation is performed here. A
passing audit checks the recorded decisions and provenance. It does not
establish that unrecorded exploratory analyses never occurred or that a
forecast safeguard is a guarantee about the realized trajectory.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from math import isfinite
from pathlib import Path
from statistics import mean
from time import perf_counter
from unittest.mock import patch

import multistage_policy_v2 as policy_v2
import run_multistage_refinement as runner
from evaluation import check_assignment, state_rows
from multistage_forecast import DEVELOPMENT as FIFTH
from multistage_forecast_v2 import load_training_forecast_v2, sample_paths
from multistage_policy import METRICS, visible_features
from pressure_exact import PressureGuardedPolicy
from run_multistage import PRIOR_WAIT
from run_stability_benchmark import CONFIGS, HIGH, pressure_for
from run_waiting_extension import fill as previous_features, policy_for as previous_policy
from run_waiting_optimization import load, save, sha
from stability_model import locked_min_mismatch, priority_cutoff
from verify_experiment import close, require
from verify_multistage import (REPLAY_TICKS, audit_run as audit_control, check_metrics,
                               digest, frontier, normalized)
from verify_tie_optimization import states


def _better(candidate, anchor, primary):
    def order(v):
        q, m, d = v["queue_value"], v["moves"], v["mismatch_rate"]
        return {"wait": (q, m, d), "moves": (m, q, d), "balanced": (q+2*m, d, m)}[primary]
    eps = 1e-8
    return (all(candidate[k] <= anchor[k]+eps for k in
                ("queue_value", "moves", "initial_high_wait", "current_high_wait"))
            and candidate["new_admissions"] >= anchor["new_admissions"]-eps
            and candidate["mismatch_rate"] <= anchor["mismatch_rate"]+.0025+eps
            and order(candidate) < order(anchor))


def _value(v):
    require(set(v) == {*METRICS, "queue_value", "mismatch_rate"}
            and all(isfinite(x) and x >= 0 for x in v.values()), "Invalid forecast vector")
    close(v["queue_value"], v["weighted_wait"]+v["terminal_wait"])
    close(v["mismatch_rate"], v["mismatch"]/v["occupied"] if v["occupied"] else 0.)
    require(v["mismatch"] <= v["occupied"] and v["terminal_wait"] <= v["weighted_wait"]
            and max(v["initial_high_wait"], v["current_high_wait"]) <= v["ordinary_wait"],
            "Impossible forecast totals")


def _decision(stats, cfg, points, assignment, anchor, reference, delta, horizon):
    n, i, j = stats["candidates"], stats["chosen"], stats["proposed"]
    lo = 1 if cfg.flexible else len(points)
    hi = (1+cfg.variants)*len(points) + (2 if cfg.flexible else 0)
    evaluated = n > 1 and horizon > 0
    require(lo <= n <= hi and 0 <= j < n and i in (0, j)
            and (i == 0) == (assignment == anchor)
            and stats["changed"] == bool(i) and stats["changed_vs_strict"] == (assignment != reference)
            and stats["budget_changed"] == (delta != points[0]["regret"])
            and stats["forecast_evaluated"] == evaluated, "Invalid candidate or anchor")
    if not cfg.flexible and i < len(points):
        require(delta == points[i]["regret"], "Strict candidate index changed")
    ref, proposal, choice = (stats["expected_"+k] for k in ("reference", "proposed", "chosen"))
    if evaluated:
        _value(ref)
        _value(proposal)
        require(_better(proposal, ref, cfg.primary) if j else proposal == ref,
                "Proposed change failed search guard")
        require(choice == (proposal if i else ref), "Reported search value differs")
    else:
        require(i == j == 0 and ref is proposal is choice is None, "Unevaluated search changed anchor")
    checked = bool(j and cfg.validation_samples)
    a, b = stats["validation_reference"], stats["validation_candidate"]
    if checked:
        _value(a)
        _value(b)
        reject = not _better(b, a, cfg.primary)
    else:
        require(a is b is None, "Unscheduled validation draws")
        reject = False
    require(stats["validation_checked"] == checked and stats["validation_rejected"] == reject
            and i == (0 if reject else j), "Confirmation or rejection fallback differs")


def _waiting(rows, s, d, prev, occupied, regret, low, loss):
    solver = previous_policy(PRIOR_WAIT, s, d)
    solver.total_occupied, solver.total_regret = occupied, regret
    solver.total_low_admitted, solver.total_score_loss = low, loss
    plan = solver(rows, s["zones"], prev, s["move_budget"])
    return plan, solver.last_audit


def _score_guard(by_id, prev, reference, assignment, low, loss, lost, counts):
    pending = set(by_id)-set(prev)
    severe = {p for p in pending if max(by_id[p]["score"], by_id[p]["initial_score"]) >= HIGH}
    ordinary = pending-severe
    req, got = set(reference)-set(prev), set(assignment)-set(prev)
    n = len(req & ordinary)
    cap = min(1, n, (low+n)//4-loss) if all(by_id[p]["score"] < HIGH for p in pending-req) else 0
    floor = min((by_id[p]["score"] for p in got), default=13)
    require(got & severe == req & severe and len(got & ordinary) == n
            and lost % 100 == 0 and 0 <= lost//100 <= cap, "Severe roster or ordinary score budget")
    if n:
        cutoff = min(by_id[p]["score"] for p in req & ordinary)
        require(all(by_id[p]["score"] >= cutoff-1 for p in got & ordinary), "Ordinary cutoff exceeded")
    require(not any(by_id[p]["wait_steps"] >= 6 and by_id[p]["score"] > floor for p in ordinary-got),
            "Rejected protected ordinary applicant while admitting a lower score")
    counts["severe_roster_checks"] += 1
    counts["priority_loss_steps"] += int(lost > 0)
    counts["ordinary_reference_admissions"] += n
    counts["lost_score_points"] += lost//100
    return n


def _replay(s, d, cfg, model, wait_model, rows, prev, admitted, arrivals, history, step, horizon, counts):
    """Drop all future requests, perturb unobserved outcomes and replay from the observed prefix."""
    t = step["t"]
    patients = {}
    for p, r in s["patients"].items():
        if r["arrival"] > t:
            continue
        n = t-r["arrival"]+1
        scores = r["scores"][:n]+[(x+1) % 13 for x in r["scores"][n:]]
        patients[p] = dict(r, scores=scores, service_steps=r["service_steps"]+1000)
    other = state_rows({"patients": patients}, t, prev, admitted)
    visible_features(other, patients, d, admitted, prev, t)
    require(other == rows, "Unobserved outcome changed visible inputs")
    stats = step["solver_stats"]
    seed = (s["seed"]*1000003+t*9176+479) % 2**32
    batches = [(cfg.samples, seed)] if stats["forecast_evaluated"] else []
    if stats["validation_checked"]:
        batches.append((cfg.validation_samples, (seed+1357913579) % 2**32))
    calls = []

    def trace_draws(*args, **kwargs):
        n, key = batches[len(calls)]
        worlds = sample_paths(*args, **kwargs)
        expected = sample_paths(rows, prev, admitted, t, arrivals, horizon, n, key, model, beds=len(s["zones"]))
        require(args[5:8] == (horizon, n, key) and worlds == expected, "Changed MC draws or validation seed")
        calls.append((n, key))
        return worlds

    solver = policy_v2.RefinedPolicy(cfg, pressure_for(s, d), d, model, wait_model, s["seed"])
    solver.total_occupied, solver.total_regret, solver.total_low_admitted, solver.total_score_loss = history
    with patch.object(policy_v2, "sample_paths", trace_draws):
        plan = solver.decide(other, s["zones"], prev, s["move_budget"], admitted, t, list(arrivals))
    def stable(x):
        return {k: v for k, v in x.items() if k != "duration_seconds"}
    require(calls == batches and plan == step["assignment"] and solver.last_audit == step["guard"]
            and stable(solver.last_stats) == stable(stats), "Decision replay failed")
    counts["hidden_future_checks"] += 1
    counts["decision_replays"] += 1
    counts["changed_replays"] += int(stats["changed"])
    counts["validation_replays"] += int(stats["validation_checked"])
    counts["rejection_replays"] += int(stats["validation_rejected"])


def audit_refined(s, run, d, cfg, model, wait_model, first_seed, counts):
    check_metrics(s, run)
    zones, M, pressure = s["zones"], s["move_budget"], pressure_for(s, d)
    arrivals = []
    low = loss = 0
    # Include actual acceptances and rejected proposals in the replay,
    # even when they fall outside the fixed clock-time subsample.
    extra = {next((x["t"] for x in run["trace"] if x["solver_stats"][flag]), None)
             for flag in ("changed", "validation_rejected")}
    for t, rows, prev, admitted, _, occupied, regret, step in states(s, run):
        sample = s["seed"] == first_seed and (t in REPLAY_TICKS or t in extra)
        visible_features(rows, s["patients"], d, admitted, prev, t)
        arrivals.append(sum(r["arrival"] == t and r["pid"] not in prev for r in rows))
        by_id = {r["pid"]: r for r in rows}
        a, assignment, stats = step["guard"], step["assignment"], step["solver_stats"]
        f = check_assignment(rows, zones, prev, M, assignment)
        k, mandatory, eligible, best = priority_cutoff(rows, zones, prev)
        lost = best-f[1]
        require(f == step["f"] and lost == step["priority_loss"] and (cfg.flexible or lost == 0),
                "Assignment, priority or reported loss differs")
        baseline = PressureGuardedPolicy(CONFIGS["budget_010"], pressure, "pressure_queue")
        baseline.total_occupied, baseline.total_regret = occupied, regret
        reference = baseline(rows, zones, prev, M)
        rf = check_assignment(rows, zones, prev, M, reference)
        b = baseline.last_audit
        counts["same_state_references"] += 1
        d0 = locked_min_mismatch(rows, zones, prev, k, mandatory, eligible)
        n = len(assignment)
        limit = (occupied+n)//100
        protected = len(rows) > len(zones)
        allowance = 0 if protected else min(limit-regret, (n+39)//40)
        star = b["minimum_mismatch"]
        delta = max(0, f[4]-star)
        h = sum(max(1, by_id[p]["remaining_est_steps"])*(100+pressure[zones[bed]])
                for p, bed in assignment.items() if by_id[p]["zone"] != zones[bed])
        expected = dict(priority_optimum=best, locked_mismatch=d0, minimum_mismatch=star,
                        mismatch_upper=min(d0, star+allowance), allowance=allowance,
                        pressure_protected=protected, cumulative_occupied=occupied+n,
                        cumulative_limit=limit, regret=delta, cumulative_regret=regret+delta,
                        forecast_cost=h, credit=occupied+n-100*(regret+delta), n=n,
                        ref_D=rf[4], ref_R=rf[5], ref_regret=rf[4]-star, flexible=cfg.flexible)
        require(all(a[key] == val for key, val in expected.items()) and 0 <= delta <= allowance
                and f[4] <= d0 and regret+delta <= limit, "Movement, pressure or mismatch budget differs")
        points = frontier(rows, zones, prev, M, pressure, b, rf, sample, counts)
        require(a["frontier"] == points, "Saved strict frontier differs")
        counts["protected_steps"] += int(protected)
        counts["positive_regret"] += int(delta > 0)
        counts["severe_roster_changes"] += int(any(
            max(by_id[p]["score"], by_id[p]["initial_score"]) >= HIGH
            for p in set(assignment) ^ set(reference)))
        anchor, af, num = reference, rf, 0
        if cfg.flexible:
            num = _score_guard(by_id, prev, reference, assignment, low, loss, lost, counts)
            old = [dict(r) for r in rows]
            previous_features(old, s, d, wait_model, PRIOR_WAIT, prev, admitted, t, arrivals[:-1])
            anchor, anchor_audit = _waiting(old, s, d, prev, occupied, regret, low, loss)
            af = check_assignment(rows, zones, prev, M, anchor)
            counts["waiting_anchors"] += 1
            if assignment == anchor:
                require(a["flex_audit"] == anchor_audit, "Prior waiting anchor log differs")
            elif a["flex_audit"] is not None:
                adjusted = [dict(r) for r in rows]
                for r in adjusted:
                    if r["pid"] in prev:
                        continue
                    survival = sum(w*(1-model.release_probability(r["zone"], r["scores_seen"], 0, end))
                                   for w, end in ((1, 1), (2, 3), (3, 6), (6, 12)))
                    r["waiting_cost"] = round(100*(survival-.08*min(24, r["wait_steps"])*(1+.1*r["score"])))
                alt, alt_audit = _waiting(adjusted, s, d, prev, occupied, regret, low, loss)
                require(assignment == alt and a["flex_audit"] == alt_audit, "Release candidate differs")
                counts["release_choices"] += 1
        if a["flex_audit"] is None:
            require(lost == 0 and dict(R=f[5], D=f[4], regret=delta) in points,
                    "Chosen strict point is outside the frontier")
        else:
            require(cfg.flexible and f[5] <= rf[5] and f[4] <= rf[4],
                    "Waiting candidate exceeded same-state movement or mismatch")
        require((a["anchor_D"], a["anchor_R"], a["anchor_score_loss"]) == (af[4], af[5], (best-af[1])//100)
                and (a["raw_loss_score"], a["n_low_ref"]) == (lost//100, num)
                and (a["total_low_admitted"], a["total_score_loss"]) == (low+num, loss+lost//100)
                and loss+lost//100 <= a["cumulative_loss_limit"] == (low+num)//4, "Score ledger differs")
        horizon = min(cfg.horizon, s["horizon"]-1-t) if cfg.clip_terminal else cfg.horizon
        require(stats["effective_horizon"] == horizon, "Incorrect planning horizon")
        _decision(stats, cfg, points, assignment, anchor, reference, delta, horizon)
        if sample:
            _replay(s, d, cfg, model, wait_model, rows, prev, admitted, arrivals,
                    (occupied, regret, low, loss), step, horizon, counts)
        low += num
        loss += lost//100
        counts["decisions"] += 1
        for key in ("changed", "changed_vs_strict", "budget_changed", "forecast_evaluated",
                    "proposed", "validation_checked", "validation_rejected"):
            counts[key+"_steps"] += int(bool(stats[key]))
    if cfg.flexible:
        require((low, loss) == (run["metrics"]["low_admissions"], run["metrics"]["priority_loss_score"]),
                "Trajectory score ledger differs")
    for key in ("changed_vs_strict", "validation_checked", "validation_rejected"):
        require(run["metrics"][key+"_steps"] == sum(x["solver_stats"][key] for x in run["trace"]),
                "Validation or change count differs")
    counts["trajectories"] += 1


def _manifest(stage, d, model):
    out = runner.OUT
    dev = stage == "development"
    plan = load(out/"protocol.json")
    protocol_hash = sha(out/"protocol.json")
    sources = runner.source_hashes()
    specs = {k: dict(beds=b, seeds=seeds, layout=layout, loads=levels)
             for k, (b, seeds, layout, levels) in runner.SPECS.items()}
    require(stage in specs and plan["stages"] == normalized(specs)
            and plan["rules"] == {name: asdict(cfg) for name, cfg in runner.RULES.items()}
            and plan["source_sha256"] == sources and plan["training"] == model.training
            and plan["design"] == normalized(d) and model.design_mean == d["estimated_mean_duration_steps"]
            and plan["targets"] == dict(wait=runner.WAIT_TARGET, move=runner.MOVE_TARGET)
            and plan["margins"] == runner.MARGINS, "Protocol or configuration changed")
    files = dict(old_protocol=runner.old.OUT/"experiment_protocol.json",
                 old_confirmation=runner.old.OUT/"confirmation_statistics.json",
                 rollout_diagnostic=out/"rollout_diagnosis.json",
                 forecast_diagnostic=out/"forecast_diagnostics.json",
                 development_cohort=runner.DEV, sealed_heldout=runner.TEST,
                 prior_forecast=FIFTH.parent/"protocol.json")
    require(all(plan[k+"_sha256"] == digest(path) for k, path in files.items()),
            "Input or diagnostic hash changed")
    if not dev:
        # Authenticate the sixth-pool choice before parsing the seventh pool.
        prior = load(out/"development_validation.json")
        require(prior["status"] == "passed" and prior["protocol_sha256"] == protocol_hash
                and prior["result_sha256"] == digest(out/"development.json")
                and prior["selection_recomputed"] == load(out/"selection.json"),
                "Development validation or frozen selection differs")
    cohort = load(runner.DEV if dev else runner.TEST)
    meta, profiles = cohort["metadata"], cohort["profiles"]
    chain = [r["sha256"] for r in model.training["cohorts"]] + [sha(FIFTH)]
    if not dev:
        chain.append(sha(runner.DEV))
    overlap = [value for key, value in meta.items() if key.startswith("fresh_") and "overlap" in key]
    require(meta["candidate_subject_offset"] == (14500 if dev else 17500)
            and meta["candidate_subject_limit"] == 3000
            and [x["sha256"] for x in meta["prior_cohorts"]] == chain
            and all(x["profiles_reconstructed_exactly"] and x["fresh_candidate_subject_overlap_count"] == 0
                    for x in meta["prior_cohorts"])
            and meta["validation"] and all(meta["validation"].values())
            and len(overlap) >= (4 if dev else 7) and all(x == 0 for x in overlap)
            and len(profiles) == meta["counts"]["complete_unique_subjects"] == len({p["profile_id"] for p in profiles}),
            "Clinical cohort provenance or recorded non-overlap differs")
    records = runner.records_for(profiles, d, stage)
    beds, seeds, _, levels = runner.SPECS[stage]
    scenario_ids = {r["id"]: r["sha256"] for r in records}
    require(len(scenario_ids) == len(records) == len(beds)*len(seeds)*len(levels), "Incomplete design grid")
    return dict(protocol_sha256=protocol_hash, source_sha256=sources,
                selection_sha256=None if dev else sha(out/"selection.json"),
                methods=list(runner.methods_for(stage)), scenarios=scenario_ids)


def _selection(result, scenarios):
    """Independently verify eligibility, seed splits, ranking and ties."""
    selected = normalized(runner.select(result, scenarios))
    seeds = sorted({s["seed"] for s in scenarios.values()})
    require(len(seeds) == 8, "Development seed split differs")
    heavy = [x for x in result["runs"] if scenarios[x["scenario"]]["level"] in {"high", "surge"}]
    overall, high = result["summary"], runner.summary(heavy)
    require(overall == selected["overall"] and high == selected["heavy"], "Selection aggregates differ")
    halves = [runner.summary([x for x in heavy if scenarios[x["scenario"]]["seed"] in group])
              for group in (seeds[:4], seeds[4:])]
    def gains(table, name):
        return [1-table[name][k]/table[runner.BASE][k]
                for k in ("weighted_wait_h_per_applicant", "moves_per_100_patient_days")]
    def checks(table, name):
        a, b, m = table[name], table[runner.BASE], runner.MARGINS
        def diff(k):
            return a[k]-b[k]
        return dict(matching=diff("matching_rate") >= m["matching"], admission=diff("admission_rate") >= m["admission"],
                    high_wait=diff("high_mean_wait_h") <= m["high_wait"], high_6h=diff("high_6h_rate") >= m["high_6h"],
                    moves=a["moves_per_100_patient_days"] <= m["move_ratio"]*b["moves_per_100_patient_days"],
                    tail=diff("p90_wait_h") <= m["p90_wait"], low_tail=diff("low_p90_wait_h") <= 1,
                    dynamic_high_wait=diff("dynamic_high_wait_h_per_applicant") <= m["dynamic_high_wait"],
                    weighted_wait=diff("weighted_wait_h_per_applicant") <= m["overall_wait"],
                    no_failures=a["fallback_count"] == a["severe_violations"] == 0)
    ranks = {}
    for name, cfg in runner.RULES.items():
        gate = dict(overall=checks(overall, name), heavy=checks(high, name))
        safe = all(all(x.values()) for x in gate.values()) and (cfg.flexible or overall[name]["priority_loss_steps"] == 0)
        w, m = gains(high, name)
        splits = [gains(table, name) for table in halves]
        eligible = safe and w >= .01 and m >= .02 and min(map(min, splits)) >= 0
        minimum, total = min(w/.01, m/.02), w/.01+m/.02
        require(selected["candidates"][name] == dict(checks=gate, safe=safe, wait_reduction=w, move_reduction=m,
                half_gains=splits, qualified=eligible, joint_direction=safe and min(w, m) > 0,
                directional=safe and max(w, m) > 0, minimum=minimum, total=total), "Incorrect selection gates")
        if safe:
            ranks[name] = (eligible, min(w, m) > 0, max(w, m) > 0,
                           (minimum, total) if eligible else (total, minimum), name)
    strict = [n for n in ranks if not runner.RULES[n].flexible]
    winner = (max(ranks, key=ranks.get) if ranks else
              max(runner.RULES, key=lambda n: selected["candidates"][n]["total"]))
    require(selected["chosen"] == winner and selected["best_strict"] == max(strict, key=ranks.get, default=None)
            and selected["qualified"] == selected["candidates"][winner]["qualified"], "Selection ranking changed")
    return selected


def audit_stage(stage, d):
    start = perf_counter()
    model = load_training_forecast_v2()
    manifest = _manifest(stage, d, model)
    path = runner.OUT/f"{stage}.json"
    result = load(path)
    methods = manifest["methods"]
    require(result["manifest"] == manifest and result["stage"] == stage and result["methods"] == methods
            and len(methods) == len(set(methods)), "Manifest or methods differ")
    # restore recalculates each digest from serialized patient trajectories and bed capacities.
    scenarios = runner.restore(result)
    require(len(scenarios) == len(result["scenarios"]) and
            {r["id"]: r["sha256"] for r in result["scenarios"]} == manifest["scenarios"],
            "Missing, duplicate or changed scenarios")
    for s in scenarios.values():
        require(len({r["profile_id"] for r in s["patients"].values()}) == len(s["patients"]),
                "Repeated clinical profile within a scenario")
    expected = {(sid, name) for sid in scenarios for name in methods}
    require(len(result["runs"]) == len(expected)
            and {(r["scenario"], r["method"]) for r in result["runs"]} == expected, "Unpaired trajectories")
    first_seed = min(s["seed"] for s in scenarios.values())
    wait_model = load(FIFTH.parent/"protocol.json")["forecast"]
    counters = {n: Counter() for n in methods}
    for run in result["runs"]:
        sid, name = run["scenario"], run["method"]
        try:
            if name in runner.RULES:
                audit_refined(scenarios[sid], run, d, runner.RULES[name], model, wait_model, first_seed, counters[name])
            else:
                audit_control(scenarios[sid], run, d, model._legacy, wait_model, first_seed, counters[name])
        except Exception as exc:
            raise AssertionError(f"{stage} {sid} {name}: {exc}") from exc
    require(runner.summary(result["runs"]) == result["summary"], "Aggregate summary differs")
    for name, group in result["summary"].items():
        metrics = [r["metrics"] for r in result["runs"] if r["method"] == name]
        require(len(metrics) == group["n"] == len(scenarios), "Incomplete aggregate")
        for key, expected_mean in group.items():
            if key != "n":
                values = [m[key] for m in metrics if m[key] is not None]
                close(mean(values) if values else None, expected_mean)
    total = sum(counters.values(), Counter())
    require(total["trajectories"] == len(expected) and
            total["decisions"] == len(methods)*sum(s["horizon"] for s in scenarios.values()),
            "Not all trajectories or decisions audited")
    report = dict(status="passed", stage=stage, scenarios=len(scenarios), by_method=counters, **total,
                  protocol_sha256=manifest["protocol_sha256"], selection_sha256=manifest["selection_sha256"],
                  verifier_sha256=sha(Path(__file__)), result_sha256=digest(path),
                  replay_seed=first_seed, replay_ticks=list(REPLAY_TICKS),
                  extra_refinement_replays=["first change", "first rejection"], audit_seconds=perf_counter()-start)
    if stage == "development":
        report["selection_recomputed"] = _selection(result, scenarios)
    save(runner.OUT/f"{stage}_validation.json", report)
    print("Verified", stage, len(scenarios), "scenarios", dict(total), flush=True)
    return result, scenarios
