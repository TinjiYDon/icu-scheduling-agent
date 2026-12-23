"""Independently reconstruct fixed-roster traces, CDFs, admission costs and comparisons.

The verifier never fits models or selects a new arm. The three result stages
are read-only and access to the eighth pool requires the validated policy.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from functools import lru_cache
from math import fsum, sqrt
from pathlib import Path
from statistics import mean, stdev
from time import perf_counter
from unittest.mock import patch

import numpy as np

import clinical_los_policy as policy
import run_clinical_los_schedule as runner
import verify_multistage_roster as old
from evaluation import check_assignment, scenario_digest, state_rows
from multistage_forecast_v2 import arrival_mean, load_training_forecast_v2, sample_paths
from multistage_policy import visible_features
from run_stability_benchmark import make_scenario, pressure_for
from stability_model import priority_cutoff
from verify_experiment import close, require
from verify_multistage import digest, normalized, REPLAY_TICKS
from verify_multistage_roster import load

OUT, BASE, PRIOR = runner.OUT, runner.BASE, runner.REFERENCE
WAIT = "weighted_wait_h_per_applicant"
MOVE = "moves_per_100_patient_days"
CANDIDATES = ("clinical_path_only", "clinical_locked_12", "clinical_locked_24", "clinical_locked_48")


def _grid(pool, design, bundle, spec):
    """Recompute the baseline curves without IDs, labels or future measurements."""
    full = [dict(zone=p["zone"], scores=p["scores"][:1], features=p["features"]) for p in pool]
    simple = [dict(zone=p["zone"], scores=p["scores"][:1]) for p in pool]
    knots, clinical = bundle.predict_curves(full, "clinical")
    sk, score = bundle.predict_curves(simple, "score")
    require(np.array_equal(sk, knots) and knots[0] == 0 and knots[-1] > 107
            and np.all(np.diff(knots) > 0), "Unexpected CDF time support")
    for curves in (clinical, score):
        require(curves.shape == (len(pool), len(knots)) and np.all(curves[:, 0] == 0)
                and np.all(curves[:, -1] == 1) and np.all(np.diff(curves, axis=1) >= 0),
                "Non-monotone or incomplete individual distribution")
    lookup = {p["profile_id"]: (u.tolist(), v.tolist()) for p, u, v in
              zip(pool, np.around(clinical, 10), np.around(score, 10))}
    require(len(lookup) == len(pool), "Profile identifiers are not unique")
    hashes = {}
    for seed in spec["seeds"]:
        for beds in spec["beds"]:
            for level in spec["loads"]:
                s = make_scenario(pool, design, seed=seed, beds=beds, layout=spec["layout"], level=level)
                s["los_knots"] = knots.tolist()
                for patient in s["patients"].values():
                    patient["clinical_cdf"], patient["score_cdf"] = lookup[patient["profile_id"]]
                hashes[f"{s['layout']}-{beds}-{level}-{seed}"] = scenario_digest(s)
    return hashes, lookup


def _cohort(path, plan):
    # The eighth file itself is never opened on the development branch.
    audit = load(OUT/"cohort_audit.json")
    groups = audit["groups"]
    boundaries = (0, 2500, 5500, 8500, 11500, 14500, 17500, 20500, 23500)
    require(audit["schema_version"] == 1 and audit["disjoint_subjects"] and audit["original_exclusions_applied"]
            and audit["uses_no_post_h24_predictors"] and audit["clinical_hours"] == list(range(24,37,2))
            and len(groups) == 8 and audit["lab_scan"]["stopped_at_prefix_boundary"]
            and audit["vital_scan"]["stopped_at_prefix_boundary"], "Source audit or disjointness missing")
    for i,g in enumerate(groups):
        require(g["candidate_rank_start"] == boundaries[i]+1 and g["candidate_rank_end"] == boundaries[i+1]
                and g["complete"]+g["incomplete"] == boundaries[i+1]-boundaries[i]
                and (i == 7 or g["exact_previous_reconstruction"]), "Candidate rank or reconstruction differs")
    original = load(runner.first.TEST)["metadata"]
    sources = audit["source_members"]
    require(audit["source_archive"] == original["source_archive"] and audit["exclusions"] == original["exclusions"]
            and all(sources[k] == v for k,v in original["source_members"].items())
            and all(sources[k]["zipped_member_uncompressed_bytes"] > 0 and "zip_crc32" in sources[k]
                    for k in ("patients","admissions","icustays","chartevents","d_items","labevents","d_labitems"))
            and groups[6]["previous_sha256"] == digest(runner.first.TEST), "MIMIC source provenance differs")
    counts = (sum(g["complete"] for g in groups[:6]), groups[6]["complete"], groups[7]["complete"])
    require(counts[:2] == (7456,1297), "Training or development split differs")
    for split, count, key in zip((runner.TRAIN,runner.DEV,runner.TEST), counts,
                                 ("train_sha256","development_sha256","sealed_test_sha256")):
        require(audit["files"][split.stem] == dict(count=count,sha256=plan[key]), "Frozen split digest differs")
    pool = load(path)
    require(pool["metadata"]["split"] == path.stem and pool["metadata"]["clinical_hours"] == audit["clinical_hours"]
            and len(pool["profiles"]) == pool["metadata"]["profiles"] == audit["files"][path.stem]["count"],
            "Actual scheduling cohort changed")
    return pool["profiles"]


def _manifest(stage, d, bundle, plan):
    require(stage in runner.SPECS and normalized(plan) == load(OUT/"schedule_protocol.json")
            and plan["design"] == d and plan["sources"] == runner.source_hashes()
            and plan["rules"] == {k: asdict(v) for k,v in runner.RULES.items()}
            and tuple(plan["candidates"]) == CANDIDATES and plan["baseline"] == PRIOR
            and plan["original"] == BASE and plan["waiting_target"] == .01
            and plan["margins"] == runner.first.MARGINS, "Frozen configuration changed")
    prediction = load(runner.PREDICTION)
    require(digest(runner.PREDICTION) == plan["prediction_selection_sha256"]
            and prediction["train_sha256"] == plan["train_sha256"]
            and prediction["dev_sha256"] == plan["development_sha256"] == digest(runner.DEV)
            and bundle.selected == prediction["selected"]
            and digest(OUT/"los_bundle.joblib") == prediction["bundle_sha256"], "Forecast changed")
    b, seeds, layout, levels = runner.SPECS[stage]
    spec = plan["stages"][stage]
    require(spec == dict(beds=list(b), seeds=list(seeds), layout=layout, loads=list(levels)),
            "Scenario specification changed")
    if stage == "development":
        choice, selection_sha = None, None
        path = runner.DEV
        methods = [BASE, PRIOR, *runner.RULES]
    else:
        choice = runner.gate()
        selection_sha = digest(OUT/"final_selection.json")
        chosen = choice["chosen"]
        conf = runner.RULES[chosen]
        locked = "matched_anchor" if conf.anchor == "clinical" else old.PRIOR_WAIT
        methods = list(dict.fromkeys([BASE, PRIOR, chosen, "matched_score", locked, "clinical_path_only"]))
        require(runner.config_for("matched_score", choice) == replace(conf, forecast_mode="score",
                anchor="score" if conf.anchor == "clinical" else "prior"), "Score comparator not matched")
        if locked == "matched_anchor":
            require(runner.config_for(locked, choice) == replace(conf, horizon=0, variants=0),
                    "Anchor-only comparator not matched")
        path = runner.TEST
        require(digest(path) == plan["sealed_test_sha256"], "Sealed profile file changed")
    require(methods == list(runner.methods_for(stage)), "Unexpected scheduling controls")
    expected, lookup = _grid(_cohort(path, plan), d, bundle, spec)
    manifest = dict(protocol_sha256=digest(OUT/"schedule_protocol.json"), source_sha256=plan["sources"],
                    selection_sha256=selection_sha, methods=methods, scenarios=expected)
    return manifest, choice, lookup


@lru_cache(maxsize=4096)
def _survival(knots, cdf):
    x = 1-np.interp(np.arange(109), knots, cdf)
    require(x[59] > 0, "Missing support for conditional survival")
    return x


def _cost(rows, s, d, cfg, model, wait_model, prev, admitted, t, arrivals):
    """Rebuild congestion using conditional survival, independent of the production dot product."""
    if cfg.anchor == "prior":
        old.previous_features(rows, s, d, wait_model, old.PRIOR_WAIT, prev, admitted, t, arrivals[:-1])
        return
    if cfg.anchor == "v2":
        old._congestion(rows, s["zones"], prev, admitted, t, arrivals, model, cfg)
        return
    k, mandatory, eligible, _ = priority_cutoff(rows, s["zones"], prev)
    queue = len(rows)-len(prev)-k
    for r in rows:
        r["waiting_cost"] = 0
    if not k or not queue:
        return
    count = min(cfg.cost_horizon, 59-t)
    certain = set(prev) | mandatory
    tied = eligible-mandatory
    share = (k-len(mandatory))/len(tied)
    survivors = {}
    knots = tuple(s["los_knots"])
    for r in rows:
        pid = r["pid"]
        age = t-admitted[pid] if pid in prev else 0
        curve = _survival(knots, tuple(r[cfg.anchor+"_cdf"]))
        survivors[pid] = curve[age+1:age+count+1]/curve[age]
    weights = []
    for j in range(count):
        predicted = fsum((1. if pid in certain else share)*(1-survivors[pid][j]) for pid in certain | tied)
        demand = queue+arrival_mean(arrivals, len(s["zones"]), j+1, model)
        weights.append(max(0., 1.-predicted/demand))
    for r in rows:
        if r["pid"] not in prev:
            cost = fsum(p*w for p,w in zip(survivors[r["pid"]], weights))
            bonus = cfg.age_weight*min(24, r["wait_steps"])*(1+.1*r["score"])
            r["waiting_cost"] = round(100*(cost-bonus))


def _replay(s, d, cfg, model, wait_model, rows, prev, admitted, arrivals, history, step, counts):
    t, stats = step["t"], step["solver_stats"]
    altered = {}
    for pid, p in s["patients"].items():
        if p["arrival"] <= t:
            n = 1+t-p["arrival"]
            altered[pid] = dict(p, scores=p["scores"][:n]+[(x+5)%13 for x in p["scores"][n:]],
                                service_steps=2000+p["service_steps"], profile_id="redacted")
    visible = state_rows(dict(patients=altered), t, prev, admitted)
    visible_features(visible, altered, d, admitted, prev, t)
    policy.visible_los(visible, altered)
    require(visible == rows, "Outcomes or unseen requests altered visible inputs")
    seed = (s["seed"]*1000003+t*9176+479) % 2**32
    horizon = min(cfg.horizon, 59-t)
    batches = [(cfg.samples, seed)] if stats["forecast_evaluated"] else []
    if stats["validation_checked"]:
        batches.append((cfg.validation_samples, (seed+1357913579) % 2**32))
    calls = []
    production = policy.clinical_paths

    def check_paths(*args, **kwargs):
        n, draw_seed = batches[len(calls)]
        paths = production(*args, **kwargs)
        expected = sample_paths(rows, prev, admitted, t, arrivals, horizon, n, draw_seed,
                                model, beds=len(s["zones"]))
        require(args[5:8] == (horizon, n, draw_seed), "Planning/confirmation seed changed")
        if cfg.forecast_mode != "v2":
            rng = np.random.default_rng(draw_seed)
            grid = np.arange(s["los_knots"][-1]+1)
            for r in sorted(rows, key=lambda x:x["rank"]):
                pid = r["pid"]
                a = t-admitted[pid] if pid in prev else 0
                cdf = np.interp(grid, s["los_knots"], r[cfg.forecast_mode+"_cdf"])
                u = rng.random(n)
                if n > 1:
                    u = (rng.permutation(n)+u)/n
                for world, q in zip(expected, u):
                    duration = np.searchsorted(cdf, cdf[a]+(1-cdf[a])*q, side="right")
                    world["patients"][pid]["service_steps"] = int(duration)
                    counts["los_quantile_checks"] += 1
        require(paths == expected, "Conditional LOS or common donor worlds differ")
        calls.append((n, draw_seed))
        return paths

    solver = policy.ClinicalRosterPolicy(cfg, pressure_for(s, d), d, model, wait_model, s["seed"], s["los_knots"])
    solver.total_occupied, solver.total_regret, solver.total_low_admitted, solver.total_score_loss = history
    with patch.object(policy, "clinical_paths", check_paths):
        chosen = solver.decide(visible, s["zones"], prev, s["move_budget"], admitted, t, list(arrivals))
    def stable(x):
        return {k:v for k,v in x.items() if k != "duration_seconds"}
    require(calls == batches and chosen == step["assignment"] and solver.last_audit == step["guard"]
            and stable(solver.last_stats) == stable(stats), "Perturbed hidden-future replay differs")
    counts["hidden_future_checks"] += 1
    counts["decision_replays"] += 1
    counts["changed_replays"] += int(stats["changed"])
    counts["validation_replays"] += int(stats["validation_checked"])
    counts["rejection_replays"] += int(stats["validation_rejected"])


def _audit(s, run, d, cfg, model, wait_model, first_seed, counts, lookup):
    old.check_metrics(s, run)
    zones, M, pressure = s["zones"], s["move_budget"], pressure_for(s, d)
    arrivals, low, loss = [], 0, 0
    sample_ticks = set(REPLAY_TICKS)
    for flag in ("changed", "validation_rejected"):
        sample_ticks.add(next((x["t"] for x in run["trace"] if x["solver_stats"][flag]), None))
    for t, rows, prev, admitted, _, occupied, regret, step in old.states(s, run):
        sample = s["seed"] == first_seed and t in sample_ticks
        visible_features(rows, s["patients"], d, admitted, prev, t)
        policy.visible_los(rows, s["patients"])
        for r in rows:
            p = s["patients"][r["pid"]]
            require(r["arrival"] <= t and r["scores_seen"] == p["scores"][:t-r["arrival"]+1]
                    and (r["clinical_cdf"], r["score_cdf"]) == lookup[p["profile_id"]]
                    and not {"service_steps", "profile_id", "residual_hours", "scores"}.intersection(r),
                    "Unobservable data or differing CDF in state")
        counts["visible_patient_checks"] += len(rows)
        arrivals.append(sum(r["arrival"] == t and r["pid"] not in prev for r in rows))
        chosen, audit, stats = step["assignment"], step["guard"], step["solver_stats"]
        f, reference, rf, points = old._physical(s, rows, prev, pressure, step, occupied, regret, sample, counts)
        require(audit["frontier"] == points and audit["n"] == len(chosen) and audit["flexible"]
                and audit["credit"] == occupied+len(chosen)-100*(regret+audit["regret"])
                and (audit["ref_D"], audit["ref_R"], audit["ref_regret"]) == (rf[4], rf[5], points[0]["regret"]),
                "Strict frontier or cumulative credit differs")
        lost = rf[1]-f[1]
        n = old._score_guard({r["pid"]:r for r in rows}, prev, reference, chosen, low, loss, lost, counts)
        ar = [dict(r) for r in rows]
        _cost(ar, s, d, cfg, model, wait_model, prev, admitted, t, arrivals)
        anchor, detail = old._waiting(ar, s, d, prev, occupied, regret, low, loss)
        af = check_assignment(ar, zones, prev, M, anchor)
        require(chosen.keys() == anchor.keys() and sorted(set(anchor)-set(prev)) == audit["anchor_admissions"]
                and audit["anchor_audit"] == detail and af[1] == f[1] and af[4] <= rf[4] and af[5] <= rf[5]
                and (audit["anchor_D"], audit["anchor_R"]) == (af[4], af[5]),
                f"t={t} anchor roster, costs or feasibility differ")
        require(audit["raw_loss_score"] == audit["anchor_score_loss"] == lost//100 and audit["n_low_ref"] == n
                and (audit["total_low_admitted"], audit["total_score_loss"]) == (low+n, loss+lost//100)
                and loss+lost//100 <= audit["cumulative_loss_limit"] == (low+n)//4, "Ordinary score ledger differs")
        path = audit["candidate_path"]
        if chosen == anchor:
            require(path == "bounded_ordinary_score", "Anchor not identified")
        elif path == "anchor_fixed_roster_flow":
            require((f[4], f[5]) == (af[4], af[5]), "Anchor flow changed certified RD")
        else:
            require(path in ("strict_fixed_roster", "strict_fixed_roster_flow") and lost == 0
                    and dict(R=f[5], D=f[4], regret=audit["regret"]) in points, "Invalid strict flow")
        horizon = min(cfg.horizon, s["horizon"]-1-t)
        bound = (len(points)+1)*(cfg.variants+1) if horizon and cfg.variants else 1
        require(stats["candidates"] <= bound and stats["effective_horizon"] == horizon
                and stats["changed_vs_strict"] == (chosen != reference)
                and stats["budget_changed"] == (audit["regret"] != audit["ref_regret"]), "Search statistics differ")
        old._guard(stats, cfg, chosen != anchor, horizon)
        if sample:
            _replay(s, d, cfg, model, wait_model, rows, prev, admitted, arrivals,
                    (occupied, regret, low, loss), step, counts)
        low += n
        loss += lost//100
        counts[path+"_steps"] += 1
        counts["decisions"] += 1
        counts["fixed_roster_checks"] += 1
        counts["anchor_cost_checks"] += 1
        for key in ("changed", "changed_vs_strict", "budget_changed", "forecast_evaluated",
                    "proposed", "validation_checked", "validation_rejected"):
            counts[key+"_steps"] += int(bool(stats[key]))
    require((low, loss) == (run["metrics"]["low_admissions"], run["metrics"]["priority_loss_score"]),
            "Final ordinary ledger differs")
    for key in ("changed_vs_strict", "validation_checked", "validation_rejected"):
        require(run["metrics"][key+"_steps"] == sum(x["solver_stats"][key] for x in run["trace"]),
                "Wrong trajectory flags")
    counts["trajectories"] += 1


def _quality(a, b):
    m = runner.first.MARGINS
    def delta(k):
        return a[k]-b[k]
    return dict(matching=delta("matching_rate") >= m["matching"], admission=delta("admission_rate") >= m["admission"],
                high_wait=delta("high_mean_wait_h") <= m["high_wait"], high_6h=delta("high_6h_rate") >= m["high_6h"],
                moves=a[MOVE] <= m["move_ratio"]*b[MOVE], tail=delta("p90_wait_h") <= m["p90_wait"],
                dynamic_high_wait=delta("dynamic_high_wait_h_per_applicant") <= m["dynamic_high_wait"],
                weighted_wait=delta(WAIT) <= m["overall_wait"], low_tail=delta("low_p90_wait_h") <= 1,
                no_failures=a["fallback_count"] == a["severe_violations"] == 0)


def _summarize(runs, columns):
    by_name = {}
    for r in runs:
        by_name.setdefault(r["method"], []).append(r["metrics"])
    out = {}
    for name, group in by_name.items():
        table = {"n": len(group)}
        for key in columns[name]:
            if key != "n":
                values = [m[key] for m in group if m.get(key) is not None]
                table[key] = mean(values) if values else None
        out[name] = table
    return out


def _selection(result, scenarios):
    heavy = [x for x in result["runs"] if scenarios[x["scenario"]]["level"] in ("high", "surge")]
    seeds = sorted({s["seed"] for s in scenarios.values()})
    require(len(seeds) == 8, "Unexpected development seed count")
    overall = _summarize(result["runs"], result["summary"])
    high = _summarize(heavy, overall)
    halves = [_summarize([r for r in heavy if scenarios[r["scenario"]]["seed"] in group], overall)
              for group in (seeds[:4], seeds[4:])]
    data = {(r["scenario"], r["method"]): r["metrics"][WAIT] for r in heavy}
    candidates = {}
    for n in CANDIDATES:
        checks = {ref: dict(overall=_quality(overall[n], overall[ref]), heavy=_quality(high[n], high[ref]))
                  for ref in (BASE, PRIOR)}
        safe = all(value for gate in checks.values() for scope in gate.values() for value in scope.values())
        w = 1-high[n][WAIT]/high[PRIOR][WAIT]
        m = 1-high[n][MOVE]/high[PRIOR][MOVE]
        half = [1-h[n][WAIT]/h[PRIOR][WAIT] for h in halves]
        differences = [mean(data[sid,n]-data[sid,PRIOR] for sid,s in scenarios.items() if s["seed"] == seed
                            and (sid,n) in data) for seed in seeds]
        candidates[n] = dict(safe=safe, checks=checks, wait_reduction=w, move_reduction=m,
                             half_wait_reductions=half, qualified=safe and w >= .01 and all(x > 0 for x in half),
                             directional=safe and w > 0, detectable_absolute_wait_h_24_clusters=2.49*stdev(differences)/sqrt(24))
    eligible = []
    for flag in ("qualified", "directional", "safe"):
        eligible = [n for n in CANDIDATES if candidates[n][flag]]
        if eligible:
            break
    winner = max(eligible or CANDIDATES, key=lambda n:(candidates[n]["wait_reduction"], candidates[n]["move_reduction"], n))
    independent = dict(chosen=winner, qualified=candidates[winner]["qualified"], candidates=candidates,
                       overall=overall, heavy=high, prediction_selection_sha256=digest(runner.PREDICTION))
    require(normalized(runner.select(result, scenarios)) == independent, "Independent scheduling selection differs")
    return independent


def _paired(result, scenarios, chosen, stage):
    """Regenerate paired seed-cluster effects on primary waiting and movement."""
    lookup = {(r["scenario"], r["method"]): r["metrics"] for r in result["runs"]}
    controls = (BASE, PRIOR, "score_locked_24") if stage == "development" else (BASE, PRIOR, "matched_score")
    comparisons = {}
    for scope in ("overall", "heavy"):
        subset = {sid:s for sid,s in scenarios.items() if scope == "overall" or s["level"] in ("high", "surge")}
        seeds = sorted({s["seed"] for s in subset.values()})
        draws = np.random.default_rng(20261222).integers(len(seeds), size=(50000, len(seeds)))
        scopes = {}
        for control in controls:
            stats = {}
            for metric in (WAIT, MOVE):
                groups = [[sid for sid,s in subset.items() if s["seed"] == seed] for seed in seeds]
                pair = np.asarray([[mean(lookup[sid, name][metric] for sid in ids)
                                    for name in (chosen,control)] for ids in groups])
                diff = pair[:, 0]-pair[:, 1]
                effects = diff[draws].mean(axis=1)
                stat = dict(candidate_mean=float(pair[:, 0].mean()), reference_mean=float(pair[:, 1].mean()),
                            difference=float(diff.mean()), upper_95=float(np.quantile(effects,.95)),
                            ci95=np.quantile(effects,[.025,.975]).tolist())
                if metric == MOVE:
                    ratio = pair[:, 0][draws].sum(axis=1)/pair[:, 1][draws].sum(axis=1)
                    stat["ratio_upper_95"] = float(np.quantile(ratio, .95))
                stats[metric] = stat
            scopes[control] = stats
        comparisons[scope] = scopes
    return dict(arm=chosen, seed_clusters=len(seeds), bootstrap_draws=50000, comparisons=comparisons)


def audit_stage(stage, d, bundle, plan):
    start = perf_counter()
    manifest, choice, lookup = _manifest(stage, d, bundle, plan)
    path = OUT/f"{stage}.json"
    result = load(path)
    methods = manifest["methods"]
    require(result["manifest"] == manifest and result["stage"] == stage and result["methods"] == methods
            and len(methods) == len(set(methods)), "Wrong result manifest, stage, or methods")
    scenarios = runner.first.restore(result)
    require(len(scenarios) == len(result["scenarios"]) and
            {r["id"]:r["sha256"] for r in result["scenarios"]} == manifest["scenarios"],
            "Scenario hashes differ from independent reconstruction")
    used = set()
    for s in scenarios.values():
        ids = {p["profile_id"] for p in s["patients"].values()}
        require(len(ids) == len(s["patients"]), "Repeated profile within one scenario")
        used.update(ids)
    pairs = {(sid,n) for sid in scenarios for n in methods}
    require(len(result["runs"]) == len(pairs) and {(r["scenario"],r["method"]) for r in result["runs"]} == pairs,
            "Unpaired result records")
    first_seed = min(s["seed"] for s in scenarios.values())
    model = load_training_forecast_v2()
    wait_model = load(old.FIFTH.parent/"protocol.json")["forecast"]
    counters = {n:Counter() for n in methods}
    for i,run in enumerate(result["runs"], 1):
        sid, n = run["scenario"], run["method"]
        try:
            if n == PRIOR:
                old.audit_roster(scenarios[sid], run, d, runner.prior.RULES[n], model, wait_model,
                                 first_seed, counters[n])
            elif n in (BASE, old.PRIOR_WAIT):
                old.audit_control(scenarios[sid], run, d, model._legacy, wait_model, first_seed, counters[n])
            else:
                _audit(scenarios[sid], run, d, runner.config_for(n, choice), model, wait_model,
                       first_seed, counters[n], lookup)
        except Exception as exc:
            raise AssertionError(f"{stage} {sid} {n}: {exc}") from exc
        if i % 96 == 0:
            print("Verified", stage, i, "/", len(result["runs"]), flush=True)
    require(_summarize(result["runs"], result["summary"]) == result["summary"] == runner.first.summary(result["runs"]),
            "Trajectory summaries differ")
    clocks = sum(s["horizon"] for s in scenarios.values())
    total = sum(counters.values(), Counter())
    rosters = len(set(methods)-{BASE, old.PRIOR_WAIT})
    require(total["trajectories"] == len(pairs) and total["decisions"] == len(methods)*clocks
            and total["fixed_roster_checks"] == clocks*rosters
            and total["anchor_cost_checks"] == clocks*(rosters-1), "Incomplete roster or physical checks")
    report = dict(status="passed", stage=stage, scenarios=len(scenarios), unique_profiles_used=len(used),
                  profiles_available=len(lookup), by_method=counters, **total,
                  protocol_sha256=manifest["protocol_sha256"], selection_sha256=manifest["selection_sha256"],
                  verifier_sha256=digest(Path(__file__)), result_sha256=digest(path), replay_seed=first_seed,
                  cohort_audit_sha256=digest(OUT/"cohort_audit.json"),
                  replay_ticks=list(REPLAY_TICKS), extra_replays=["first change", "first rejection"])
    if stage == "development":
        choice = report["selection_recomputed"] = _selection(result, scenarios)
    report["paired_recomputed"] = _paired(result, scenarios, choice["chosen"], stage)
    report["audit_seconds"] = perf_counter()-start
    print("Verified", stage, len(scenarios), "scenarios", dict(total), flush=True)
    return result, scenarios, report


