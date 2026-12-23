"""Independent checks of a fixed-roster rollout on reconstructed patient states.

Roster equality is local to the anchor on the realized state. It does not
imply equal future queues to those of an independently run anchor policy.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from functools import lru_cache
from math import fsum
from pathlib import Path
from statistics import mean
from time import perf_counter
from unittest.mock import patch

from evaluation import check_assignment, state_rows
import multistage_roster_policy as policy
import run_multistage_roster as runner
from multistage_forecast_v2 import arrival_mean, load_training_forecast_v2, sample_paths
from multistage_policy import visible_features
from pressure_exact import PressureGuardedPolicy
from run_multistage import PRIOR_WAIT
from run_stability_benchmark import CONFIGS, pressure_for
from run_waiting_extension import fill as previous_features
from run_waiting_optimization import load, save, sha
from stability_model import locked_min_mismatch, priority_cutoff
from verify_experiment import close, require
from verify_multistage import REPLAY_TICKS, check_metrics, digest, frontier, normalized
from verify_multistage_refinement import (FIFTH, _better, _manifest as first_manifest, _score_guard, _value, _waiting,
                                         audit_control, audit_refined)
from verify_tie_optimization import states


def _physical(s, rows, prev, pressure, step, occupied, regret, sample, counts):
    zones, M = s["zones"], s["move_budget"]
    assignment, a = step["assignment"], step["guard"]
    f = check_assignment(rows, zones, prev, M, assignment)
    k, mandatory, eligible, best = priority_cutoff(rows, zones, prev)
    baseline = PressureGuardedPolicy(CONFIGS["budget_010"], pressure, "pressure_queue")
    baseline.total_occupied, baseline.total_regret = occupied, regret
    reference = baseline(rows, zones, prev, M)
    rf = check_assignment(rows, zones, prev, M, reference)
    b = baseline.last_audit
    require(f == step["f"] and best == rf[1] and best-f[1] == step["priority_loss"],
            "Incorrect physical or admission objectives")
    d0 = locked_min_mismatch(rows, zones, prev, k, mandatory, eligible)
    star = b["minimum_mismatch"]
    delta = max(0, f[4]-star)
    n = len(assignment)
    limit = (occupied+n)//100
    protected = len(rows) > len(zones)
    allowance = 0 if protected else min(limit-regret, (n+39)//40)
    by_id = {r["pid"]: r for r in rows}
    exposure = sum(max(1, by_id[p]["remaining_est_steps"])*(100+pressure[zones[bed]])
                   for p, bed in assignment.items() if by_id[p]["zone"] != zones[bed])
    expected = dict(priority_optimum=best, locked_mismatch=d0, minimum_mismatch=star,
                    mismatch_upper=min(d0, star+allowance), allowance=allowance,
                    pressure_protected=protected, cumulative_occupied=occupied+n,
                    cumulative_limit=limit, regret=delta, cumulative_regret=regret+delta,
                    forecast_cost=exposure)
    require(all(a[key] == val for key, val in expected.items()) and 0 <= delta <= allowance
            and f[4] <= d0 and regret+delta <= limit, "Pressure, mismatch or exposure budget differs")
    points = frontier(rows, zones, prev, M, pressure, b, rf, sample, counts)
    counts["same_state_references"] += 1
    counts["protected_steps"] += int(protected)
    counts["positive_regret"] += int(delta > 0)
    return f, reference, rf, points


def _guard(stats, cfg, changed, horizon):
    n, i, j = stats["candidates"], stats["chosen"], stats["proposed"]
    evaluated = n > 1 and horizon > 0
    require(n >= 1 and 0 <= j < n and i in (0, j) and bool(i) == changed == stats["changed"]
            and stats["forecast_evaluated"] == evaluated, "Changed assignment or anchor index differs")
    ref, proposal, choice = (stats["expected_"+k] for k in ("reference", "proposed", "chosen"))
    if evaluated:
        _value(ref)
        _value(proposal)
        require(_better(proposal, ref, cfg.primary) if j else proposal == ref,
                "Proposed change failed search guard")
        require(choice == (proposal if i else ref), "Wrong expected cost of chosen allocation")
    else:
        require(i == j == 0 and ref is proposal is choice is None, "Unevaluated search changed anchor")
    checked = bool(j and cfg.validation_samples)
    a, b = stats["validation_reference"], stats["validation_candidate"]
    if checked:
        _value(a)
        _value(b)
        reject = not _better(b, a, cfg.primary)
    else:
        require(a is b is None, "Unexpected validation draws")
        reject = False
    require(stats["validation_checked"] == checked and stats["validation_rejected"] == reject
            and i == (0 if reject else j), "Confirmation or rejection fallback differs")


def _perturb(s, d, rows, prev, admitted, t):
    patients = {}
    for p, r in s["patients"].items():
        if r["arrival"] > t:
            continue
        n = t-r["arrival"]+1
        suffix = [(x+1) % 13 for x in r["scores"][n:]]
        patients[p] = dict(r, scores=r["scores"][:n]+suffix, service_steps=r["service_steps"]+1000)
    other = state_rows({"patients": patients}, t, prev, admitted)
    visible_features(other, patients, d, admitted, prev, t)
    require(other == rows, "Hidden service times, scores or requests changed the visible state")
    return other


@lru_cache(maxsize=32768)
def _release(model, zone, prefix, spent, end):
    return [model.release_probability(zone, prefix, spent, j) for j in range(1, end+1)]


def _congestion(rows, zones, prev, admitted, t, arrivals, model, cfg):
    """Construct anchor costs from cutoff sets, independently of the production feature builder."""
    k, mandatory, eligible, _ = priority_cutoff(rows, zones, prev)
    q = len(rows)-len(prev)-k
    for r in rows:
        r["waiting_cost"] = 0
    if not k or not q:
        return
    tied = eligible-mandatory
    share = (k-len(mandatory))/len(tied)
    certain = set(prev) | mandatory
    end = min(cfg.cost_horizon, 59-t)
    release = {r["pid"]: _release(model, r["zone"], tuple(r["scores_seen"]),
                                  t-admitted[r["pid"]] if r["pid"] in prev else 0, end) for r in rows}
    weights = []
    for j in range(end):
        freed = fsum((1. if p in certain else share)*release[p][j] for p in certain | tied)
        demand = q+arrival_mean(arrivals, len(zones), j+1, model)
        weights.append(max(0., 1.-freed/demand))
    for r in rows:
        if r["pid"] not in prev:
            occupancy = fsum(w*(1-p) for w, p in zip(weights, release[r["pid"]]))
            age = cfg.age_weight*min(24, r["wait_steps"])*(1+.1*r["score"])
            r["waiting_cost"] = round(100*(occupancy-age))


def _replay(s, d, cfg, model, wait_model, rows, prev, admitted, arrivals, history, step, horizon, counts):
    t, stats = step["t"], step["solver_stats"]
    other = _perturb(s, d, rows, prev, admitted, t)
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

    solver = policy.RosterPolicy(cfg, pressure_for(s, d), d, model, wait_model, s["seed"])
    solver.total_occupied, solver.total_regret, solver.total_low_admitted, solver.total_score_loss = history
    with patch.object(policy, "sample_paths", trace_draws):
        plan = solver.decide(other, s["zones"], prev, s["move_budget"], admitted, t, list(arrivals))
    def stable(x):
        return {k: v for k, v in x.items() if k != "duration_seconds"}
    require(calls == batches and plan == step["assignment"] and solver.last_audit == step["guard"]
            and stable(solver.last_stats) == stable(stats), "Hidden future replay failed")
    counts["hidden_future_checks"] += 1
    counts["decision_replays"] += 1
    counts["changed_replays"] += int(stats["changed"])
    counts["validation_replays"] += int(stats["validation_checked"])
    counts["rejection_replays"] += int(stats["validation_rejected"])


def audit_roster(s, run, d, cfg, model, wait_model, first_seed, counts):
    check_metrics(s, run)
    zones, M, pressure = s["zones"], s["move_budget"], pressure_for(s, d)
    arrivals = []
    low = loss = 0
    extra = {next((x["t"] for x in run["trace"] if x["solver_stats"][flag]), None)
             for flag in ("changed", "validation_rejected")}
    for t, rows, prev, admitted, _, occupied, regret, step in states(s, run):
        sample = s["seed"] == first_seed and (t in REPLAY_TICKS or t in extra)
        visible_features(rows, s["patients"], d, admitted, prev, t)
        arrivals.append(sum(r["arrival"] == t and r["pid"] not in prev for r in rows))
        assignment, a, stats = step["assignment"], step["guard"], step["solver_stats"]
        f, reference, rf, points = _physical(s, rows, prev, pressure, step, occupied, regret, sample, counts)
        require(a["frontier"] == points and a["n"] == len(assignment) and a["flexible"]
                and a["credit"] == occupied+len(assignment)-100*(regret+a["regret"])
                and (a["ref_D"], a["ref_R"], a["ref_regret"]) == (rf[4], rf[5], points[0]["regret"]),
                "Strict reference or frontier differs")
        by_id = {r["pid"]: r for r in rows}
        lost = rf[1]-f[1]
        num = _score_guard(by_id, prev, reference, assignment, low, loss, lost, counts)
        anchor_rows = [dict(r) for r in rows]
        if cfg.anchor == "prior":
            previous_features(anchor_rows, s, d, wait_model, PRIOR_WAIT, prev, admitted, t, arrivals[:-1])
        else:
            require(cfg.anchor == "congestion", "Unknown anchor")
            _congestion(anchor_rows, zones, prev, admitted, t, arrivals, model, cfg)
        anchor, anchor_audit = _waiting(anchor_rows, s, d, prev, occupied, regret, low, loss)
        af = check_assignment(rows, zones, prev, M, anchor)
        require(assignment.keys() == anchor.keys() and sorted(set(anchor)-set(prev)) == a["anchor_admissions"]
                and a["anchor_audit"] == anchor_audit and af[1] == f[1]
                and af[4] <= rf[4] and af[5] <= rf[5] and (a["anchor_D"], a["anchor_R"]) == (af[4], af[5]),
                "Fixed admissions, anchor objective or anchor audit differs")
        require(a["raw_loss_score"] == a["anchor_score_loss"] == lost//100 and a["n_low_ref"] == num
                and (a["total_low_admitted"], a["total_score_loss"]) == (low+num, loss+lost//100)
                and loss+lost//100 <= a["cumulative_loss_limit"] == (low+num)//4,
                "Ordinary score ledger differs")
        path = a["candidate_path"]
        if assignment == anchor:
            require(path == "bounded_ordinary_score", "Anchor mislabeled")
        elif path == "anchor_fixed_roster_flow":
            require((f[5], f[4]) == (af[5], af[4]), "Anchor flow changed its movement/mismatch point")
        else:
            require(path in ("strict_fixed_roster", "strict_fixed_roster_flow") and lost == 0
                    and dict(R=f[5], D=f[4], regret=a["regret"]) in points, "Strict roster point changed")
        counts[path+"_steps"] += 1
        counts["fixed_roster_checks"] += 1
        horizon = min(cfg.horizon, s["horizon"]-1-t)
        upper = (len(points)+1)*(cfg.variants+1) if horizon and cfg.variants else 1
        require(stats["candidates"] <= upper and stats["effective_horizon"] == horizon
                and stats["changed_vs_strict"] == (assignment != reference)
                and stats["budget_changed"] == (a["regret"] != a["ref_regret"]), "Incorrect search statistics")
        _guard(stats, cfg, assignment != anchor, horizon)
        if sample:
            _replay(s, d, cfg, model, wait_model, rows, prev, admitted, arrivals,
                    (occupied, regret, low, loss), step, horizon, counts)
        low += num
        loss += lost//100
        counts["decisions"] += 1
        for key in ("changed", "changed_vs_strict", "budget_changed", "forecast_evaluated",
                    "proposed", "validation_checked", "validation_rejected"):
            counts[key+"_steps"] += int(bool(stats[key]))
    require((low, loss) == (run["metrics"]["low_admissions"], run["metrics"]["priority_loss_score"]),
            "Trajectory score ledger differs")
    for key in ("changed_vs_strict", "validation_checked", "validation_rejected"):
        require(run["metrics"][key+"_steps"] == sum(x["solver_stats"][key] for x in run["trace"]),
                "Trajectory change or confirmation counts differ")
    counts["trajectories"] += 1


def _manifest(stage, d, plan, model):
    first, out = runner.first, runner.OUT
    protocol_hash = sha(out/"protocol.json")
    prior = load(first.OUT/"development_validation.json")
    files = ("multistage_roster_policy.py", "multistage_admission_refinement.py", "run_multistage_roster.py")
    sources = {name: sha(Path(__file__).with_name(name)) for name in files}
    require(plan == load(out/"protocol.json") and sources == plan["source_sha256"]
            and plan["rules"] == {name: asdict(cfg) for name, cfg in runner.RULES.items()}
            and plan["stages"] == load(first.OUT/"protocol.json")["stages"]
            and plan["sealed_cohort"] == digest(first.TEST)
            and plan["first_protocol"] == prior["protocol_sha256"] == sha(first.OUT/"protocol.json")
            and plan["first_selection"] == sha(first.OUT/"selection.json")
            and plan["first_development"] == prior["result_sha256"] == digest(first.OUT/"development.json")
            and prior["status"] == "passed" and prior["selection_recomputed"] == load(first.OUT/"selection.json"),
            "Frozen inputs or first-stage selection differ")
    if stage == "development":
        methods = list(runner.RULES)
        selection_hash = None
    else:
        # Check both validated selections before allowing first_manifest to load test records.
        audit = load(out/"development_validation.json")
        choice = load(out/"selection.json")
        require(audit["status"] == "passed" and audit["protocol_sha256"] == protocol_hash
                and audit["result_sha256"] == digest(out/"development.json")
                and audit["selection_recomputed"] == choice, "Unverified second-stage selection")
        previous = prior["selection_recomputed"]
        names = (first.BASE, first.OLD, PRIOR_WAIT, "forecast_v2_only", previous["chosen"],
                 previous["best_strict"], choice["chosen"], choice["best_roster"])
        methods = list(dict.fromkeys(n for n in names if n))
        selection_hash = sha(out/"selection.json")
    require(methods == list(runner.methods_for(stage)), "Incorrect study arms")
    # This authenticates all earlier sources, historical training data and
    # non-overlap records, then regenerates every scenario from the same design.
    grid = first_manifest(stage, d, model)["scenarios"]
    return dict(protocol_sha256=protocol_hash, selection_sha256=selection_hash,
                source_sha256=sources, methods=methods, scenarios=grid)


def _selection(result, scenarios):
    first = runner.first
    selected = normalized(runner.select(result, scenarios))
    prior = load(first.OUT/"development.json")
    require(prior["manifest"]["scenarios"] == result["manifest"]["scenarios"],
            "Development rounds used different scenarios")
    runs = prior["runs"]+result["runs"]
    heavy = [x for x in runs if scenarios[x["scenario"]]["level"] in ("high", "surge")]
    seeds = sorted({s["seed"] for s in scenarios.values()})
    whole, high = first.summary(runs), first.summary(heavy)
    require(len(seeds) == 8 and whole == selected["overall"] and high == selected["heavy"],
            "Incorrect development summaries")
    halves = [first.summary([x for x in heavy if scenarios[x["scenario"]]["seed"] in group])
              for group in (seeds[:4], seeds[4:])]

    def gains(table, name):
        return [1-table[name][k]/table[first.BASE][k]
                for k in ("weighted_wait_h_per_applicant", "moves_per_100_patient_days")]

    def checks(table, name):
        a, b, m = table[name], table[first.BASE], first.MARGINS
        def diff(k):
            return a[k]-b[k]
        return dict(matching=diff("matching_rate") >= m["matching"], admission=diff("admission_rate") >= m["admission"],
                    high_wait=diff("high_mean_wait_h") <= m["high_wait"], high_6h=diff("high_6h_rate") >= m["high_6h"],
                    moves=a["moves_per_100_patient_days"] <= m["move_ratio"]*b["moves_per_100_patient_days"],
                    tail=diff("p90_wait_h") <= m["p90_wait"], low_tail=diff("low_p90_wait_h") <= 1,
                    dynamic_high_wait=diff("dynamic_high_wait_h_per_applicant") <= m["dynamic_high_wait"],
                    weighted_wait=diff("weighted_wait_h_per_applicant") <= m["overall_wait"],
                    no_failures=a["fallback_count"] == a["severe_violations"] == 0)

    rules = {**first.RULES, **runner.RULES}
    require(len(rules) == 7 and set(selected["candidates"]) == set(rules), "Incorrect selection pool")
    ranks = {}
    for name, cfg in rules.items():
        gate = dict(overall=checks(whole, name), heavy=checks(high, name))
        safe = all(all(x.values()) for x in gate.values()) and (cfg.flexible or whole[name]["priority_loss_steps"] == 0)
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
    roster = [n for n in ranks if n in runner.RULES]
    winner = (max(ranks, key=ranks.get) if ranks else max(rules, key=lambda n: selected["candidates"][n]["total"]))
    require(selected["chosen"] == winner and selected["best_roster"] == max(roster, key=ranks.get, default=None)
            and selected["qualified"] == selected["candidates"][winner]["qualified"], "Selection ranking changed")
    return selected


def audit_stage(stage, d, plan):
    start = perf_counter()
    model = load_training_forecast_v2()
    manifest = _manifest(stage, d, plan, model)
    path = runner.OUT/f"{stage}.json"
    result = load(path)
    methods = manifest["methods"]
    require(result["manifest"] == manifest and result["stage"] == stage and result["methods"] == methods
            and len(methods) == len(set(methods)), "Manifest or methods differ")
    scenarios = runner.first.restore(result)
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
                audit_roster(scenarios[sid], run, d, runner.RULES[name], model, wait_model, first_seed, counters[name])
            elif name in runner.first.RULES:
                audit_refined(scenarios[sid], run, d, runner.first.RULES[name], model, wait_model, first_seed, counters[name])
            else:
                audit_control(scenarios[sid], run, d, model._legacy, wait_model, first_seed, counters[name])
        except Exception as exc:
            raise AssertionError(f"{stage} {sid} {name}: {exc}") from exc
    require(runner.first.summary(result["runs"]) == result["summary"], "Aggregate summary differs")
    for name, group in result["summary"].items():
        metrics = [r["metrics"] for r in result["runs"] if r["method"] == name]
        require(len(metrics) == group["n"] == len(scenarios), "Incomplete aggregate")
        for key, expected_mean in group.items():
            if key != "n":
                values = [m[key] for m in metrics if m[key] is not None]
                close(mean(values) if values else None, expected_mean)
    total = sum(counters.values(), Counter())
    clocks = sum(s["horizon"] for s in scenarios.values())
    require(total["trajectories"] == len(expected) and total["decisions"] == len(methods)*clocks
            and total["fixed_roster_checks"] == len(set(methods) & set(runner.RULES))*clocks,
            "Incomplete decision checks")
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
