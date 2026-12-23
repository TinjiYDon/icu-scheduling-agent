"""Independently reconstruct equity decisions, archived controls and statistical gates."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from pathlib import Path
from statistics import mean
from time import perf_counter
import json
import os
import zipfile

import numpy as np
from ortools.sat.python import cp_model

import prepare_los_cohorts as cohorts
import verify_churn_refinement as previous
import verify_clinical_los_schedule as los
import verify_multistage_roster as roster
from clinical_los_policy import ClinicalConfig
from evaluation import check_assignment, scenario_digest
from run_waiting_optimization import EXTRA, METRICS, PAIR_METRICS
from run_stability_benchmark import pressure_for
from verify_experiment import require


OUT = cohorts.base.ROOT / "output/icu_equity_refinement"
DEV = previous.TEST
TEST = OUT / "sealed_test_profiles.json"
GROUPS = ("current_high", "current_lower", "protected", "unprotected")
GROUP_KEYS = tuple(f"{g}_{k}" for g in GROUPS for k in ("move_rate", "matching_rate", "moves", "occupied"))
load, digest = previous.load, previous.digest


def verify_cohort(stage, plan, selected):
    require(stage == "development" or selected is not None, "Tenth access requires validated selection")
    audit = load(OUT / "cohort_audit.json")
    pred = load(previous.OUT / "cohort_audit.json")
    require(audit["schema_version"] == 1 and audit["prior_churn_audit_sha256"] == digest(previous.OUT / "cohort_audit.json")
            and audit["prior_churn_files"] == pred["files"]
            and audit["prior_los_audit_sha256"] == pred["prior_los_audit_sha256"]
            and audit["prior_los_files"] == pred["prior_los_files"] and audit["prior_groups"] == pred["prior_groups"],
            "Previous cohort audit chain differs")
    require(all(audit[k] for k in ("exact_ninth_reconstruction", "exact_eighth_reconstruction_verified_from_prior_audit",
                                    "prior_first_seven_cohort_hash_chain_verified", "disjoint_subjects",
                                    "original_exclusions_applied", "uses_no_post_h24_predictors"))
            and audit["ninth_profiles_reconstructed"] == pred["complete"], "Reconstruction audit missing")
    require((audit["candidate_rank_start"], audit["candidate_rank_end"], audit["candidate_count"]) == (26501, 29500, 3000)
            and audit["complete"] + audit["incomplete"] == 3000 and audit["profile_id_prefix"] == "EQ"
            and audit["selection_counts"]["candidate_distinct_subjects"] == 29500
            and all(audit[k] == pred[k] for k in ("source_archive", "source_members", "exclusions", "clinical_hours", "selection",
                                                  "lab_items", "vital_items", "feature_cutoff", "duration_label", "clinical_scores"))
            and audit["lab_scan"]["stopped_at_prefix_boundary"] and audit["vital_scan"]["stopped_at_prefix_boundary"],
            "Independent tenth cohort frame or source metadata differs")
    require(plan["cohort_audit_sha256"] == digest(OUT / "cohort_audit.json")
            and plan["development_cohort_sha256"] == digest(DEV)
            and plan["sealed_test_sha256"] == audit["files"][TEST.stem]["sha256"], "Frozen cohort fingerprint differs")
    # The predecessor's confirmation verifier scans the entire raw stays table.
    # Use its development branch for the earlier chain, then validate CH directly.
    eighth = previous.verify_cohort_manifest("development")
    keys = sorted(eighth[0]["features"])
    require(pred["files"][DEV.stem]["sha256"] == digest(DEV)
            and pred["candidate_rank_end"] + 1 == audit["candidate_rank_start"],
            "Ninth hash or boundary differs")
    dev_profiles = _profiles(DEV, pred, keys, "CH")
    if stage == "development":
        return dev_profiles
    require(digest(TEST) == plan["sealed_test_sha256"], "Sealed tenth cohort changed")
    with zipfile.ZipFile(cohorts.base.ARCHIVE) as archive:
        for item in audit["source_members"].values():
            info = archive.getinfo(item["member"])
            require(info.CRC == item["zip_crc32"] and info.file_size == item["zipped_member_uncompressed_bytes"], "Source fingerprint changed")
        excluded, exclusion_meta = cohorts.base.excluded_subjects()
        require(len(excluded) == 202 and exclusion_meta == audit["exclusions"], "Original exclusions differ")
        stats = Counter()
        stays = cohorts.base.choose_stays(archive, archive.getinfo(audit["source_members"]["icustays"]["member"]), excluded, 29500, stats)
        subjects = list(stays)
        require(len(subjects) == len(set(subjects)) == 29500 and subjects == sorted(subjects)
                and not set(subjects) & excluded and dict(stats) == audit["selection_counts"], "Raw candidate frame differs")
    return _profiles(TEST, audit, keys, "EQ")


def _profiles(path, audit, expected_keys, prefix):
    payload = load(path)
    meta, profiles = payload["metadata"], payload["profiles"]
    require(len(profiles) == meta["profiles"] == audit["complete"] == audit["files"][path.stem]["count"]
            and meta["split"] == path.stem and meta["feature_keys"] == expected_keys and len(expected_keys) == 113
            and meta["clinical_hours"] == audit["clinical_hours"], "Cohort profile schema differs")
    coverage = Counter()
    for index, p in enumerate(profiles, 1):
        require(set(p) == {"profile_id", "zone", "scores", "residual_hours", "features"}
                and p["profile_id"] == f"{prefix}{index:04d}" and len(p["scores"]) == 7
                and all(type(s) is int and 0 <= s <= 12 for s in p["scores"]) and p["residual_hours"] > 0
                and sorted(p["features"]) == expected_keys, "Exported identifiers or malformed profile")
        coverage.update(k for k, v in p["features"].items() if v is not None)
    require({k: coverage[k] for k in expected_keys} == meta["feature_nonmissing_counts"]
            and all(coverage[k] == len(profiles) for k in ("lab_platelet_min", "lab_bilirubin_max", "lab_creatinine_max")), "Feature coverage differs")
    return profiles


def independent_group_metrics(scenario, run):
    """Compute each group directly from the realized historical score and bed histories."""
    counts = {g: Counter() for g in GROUPS}
    for tick, rows, prev, _, _, _, _, step in roster.states(scenario, run):
        for row in rows:
            p = row["pid"]
            a = step["assignment"]
            if p not in a:
                continue
            score = row["score"]
            initial = scenario["patients"][p]["scores"][0]
            for group, valid in (("current_high", score >= 4), ("current_lower", score < 4),
                                 ("protected", max(score, initial) >= 4), ("unprotected", max(score, initial) < 4)):
                if valid:
                    c = counts[group]
                    c["occupied"] += 1
                    c["moves"] += int(p in prev and prev[p] != a[p])
                    c["matched"] += int(scenario["zones"][a[p]] == row["zone"])
    values = {}
    for group, c in counts.items():
        n = c["occupied"]
        values.update({f"{group}_occupied": n, f"{group}_moves": c["moves"],
                       f"{group}_matching_rate": c["matched"] / n if n else None,
                       f"{group}_move_rate": 1200*c["moves"] / n if n else None})
    return values


def _groups(rows, default):
    high = {r["pid"] for r in rows if r["pid"] in default and r["score"] >= 4}
    union = {r["pid"] for r in rows if r["pid"] in default and max(r["score"], r["initial_score"]) >= 4}
    return high, union


def _costs(scenario, rows, default, prev, admitted, tick, moves):
    burden, disruption = {}, {}
    for r in rows:
        p = r["pid"]
        if p not in default:
            continue
        age = tick - admitted[p] if p in prev else 0
        cdf = np.interp(age + np.arange(12), scenario["los_knots"], r["clinical_cdf"])
        conditional = np.clip((cdf - cdf[0])/(1-cdf[0]), 0., 1.) if cdf[0] < 1 else np.r_[0., np.ones(11)]
        burden[p] = round(100 * float(np.sum(1-conditional)))
        disruption[p] = 10000 * (min(3, moves[p]) + (age <= 3))
    return burden, disruption


def _values(rows, zones, prev, assignment, pressure, costs, cfg):
    by_id = {r["pid"]:r for r in rows}
    high, union = _groups(rows, assignment)
    matched = {p for p,b in assignment.items() if zones[b] == by_id[p]["zone"]}
    moved = {p for p,b in prev.items() if assignment[p] != b}
    burden, disruption = costs
    exposure = sum(burden[p]*(100+pressure[zones[b]]) for p,b in assignment.items() if p not in matched)
    exposure += sum(disruption[p] for p in moved)
    hm, um = len(moved & high), len(moved & union)
    objective = [hm, um, exposure] if cfg.lex_high else [exposure+cfg.high_penalty*hm]
    return dict(R=len(moved), D=len(assignment)-len(matched), exposure=exposure, objective=objective,
                high_moves=hm, protected_moves=um, high_matches=len(high & matched), protected_matches=len(union & matched),
                ordinary_matches=len(matched-union), ordinary_moves=len(moved-union), lower_matches=len(matched-high), lower_moves=len(moved-high))


def _certify_optimum(rows, zones, prev, default, pressure, costs, cfg, slack, baseline, alternate):
    """Independent unreduced full ward-domain CP-SAT certificate of the reported objective."""
    by_id = {r["pid"]:r for r in rows}
    high, union = _groups(rows, default)
    caps = Counter(zones.values())
    p_zone = {p:by_id[p]["zone"] for p in default}
    old = {p:zones[b] for p,b in prev.items()}
    base = {p:zones[b] for p,b in default.items()}
    model = cp_model.CpModel()
    x = {(p,g):model.new_bool_var(f"{p}_{g}") for p in default for g in caps}
    for p in default:
        model.add_exactly_one(x[p,g] for g in caps)
        if old.get(p) == p_zone[p] or (p in union and base[p] == p_zone[p]):
            model.add(x[p,p_zone[p]] == 1)
    for g,n in caps.items():
        model.add(sum(x[p,g] for p in default) <= n)
    miss = [v for (p,g),v in x.items() if p_zone[p] != g]
    moved = {(p,g):v for (p,g),v in x.items() if p in old and old[p] != g}
    model.add(sum(miss) == baseline["D"])
    model.add(sum(moved.values()) == baseline["R"])
    hm = sum(v for (p,g),v in moved.items() if p in high)
    um = sum(v for (p,g),v in moved.items() if p in union)
    model.add(hm <= baseline["high_moves"])
    model.add(um <= baseline["protected_moves"])
    for group,key in ((high,"high_matches"),(union,"protected_matches")):
        matched = sum(x[p,p_zone[p]] for p in group)
        model.add(matched >= baseline[key]); model.add(matched <= baseline[key]+slack)
    burden, disruption = costs
    h = sum((burden[p]*(100+pressure[g])*(g != p_zone[p]) + disruption[p]*(p in old and old[p] != g))*v
            for (p,g),v in x.items())
    objectives = (hm, um, h) if cfg.lex_high else (h+cfg.high_penalty*hm,)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 20
    for index, (objective, expected) in enumerate(zip(objectives, alternate["objective"], strict=True)):
        model.minimize(objective)
        status = solver.solve(model)
        require(status == cp_model.OPTIMAL,
                f"Independent objective {index} not certified: {solver.status_name(status)}")
        # CP-SAT reports a rescaled double in objective_value. Evaluate the
        # original integer expression on the certified solution without rounding.
        actual = solver.value(objective)
        require(actual == expected,
                f"Independent integer objective {index} differs: {actual} vs {expected}")
        model.add(objective == expected)


def audit_equity(scenario, run, design, cfg, model, wait_model, first_seed, counts, lookup):
    roster.check_metrics(scenario, run)
    zones, M = scenario["zones"], scenario["move_budget"]
    pressure = pressure_for(scenario, design)
    clinical_cfg = ClinicalConfig(cost_horizon=48)
    low = loss = lower_n = union_n = lower_loss = union_loss = 0
    arrivals = []
    sample_ticks = set(los.REPLAY_TICKS)
    for flag in ("considered", "accepted"):
        sample_ticks.add(next((s["t"] for s in run["trace"] if s["guard"]["equity"][flag]), None))
    for tick, rows, prev, admitted, moves, occupied, regret, step in roster.states(scenario, run):
        previous.visible_state(scenario, design, rows, prev, admitted, tick)
        require(all((r["clinical_cdf"],r["score_cdf"]) == lookup[scenario["patients"][r["pid"]]["profile_id"]] for r in rows),
                "Visible CDF differs")
        arrivals.append(sum(r["arrival"] == tick and r["pid"] not in prev for r in rows))
        chosen, guard, stats = step["assignment"], step["guard"], step["solver_stats"]
        h = guard["equity"]
        default = h["default_assignment"] if h["considered"] else chosen
        f, df = check_assignment(rows,zones,prev,M,chosen), check_assignment(rows,zones,prev,M,default)
        require(f == step["f"] and chosen.keys() == default.keys() and (f[1],f[4],f[5]) == (df[1],df[4],df[5]), "Primary roster/R/D differs")
        by_id = {r["pid"]:r for r in rows}
        high, union = _groups(rows, default)
        require(all(default[p] == b or (zones[b] != by_id[p]["zone"] and zones[default[p]] != zones[b])
                    for p,b in prev.items()), "Matched incumbent moved or within-ward anchor swap")
        sample = scenario["seed"] == first_seed and tick in sample_ticks
        baseline_guard = {k:v for k,v in guard.items() if k != "equity"}
        baseline_guard.update(forecast_cost=h["default_forecast_cost"],candidate_path=h["default_path"])
        baseline_stats = {k:v for k,v in stats.items() if not k.startswith("equity_") and k != "total_seconds"}
        base_step = dict(step,assignment=default,f=df,guard=baseline_guard,solver_stats=baseline_stats)
        _, strict, sf, points = roster._physical(scenario,rows,prev,pressure,base_step,occupied,regret,sample,counts)
        require(baseline_guard["frontier"] == points and baseline_guard["n"] == len(default)
                and (baseline_guard["ref_D"],baseline_guard["ref_R"],baseline_guard["ref_regret"]) == (sf[4],sf[5],points[0]["regret"])
                and baseline_guard["credit"] == occupied+len(default)-100*(regret+baseline_guard["regret"]), "Strict frontier or credit differs")
        anchor_rows = [dict(r) for r in rows]
        los._cost(anchor_rows,scenario,design,clinical_cfg,model,wait_model,prev,admitted,tick,arrivals)
        anchor, detail = roster._waiting(anchor_rows,scenario,design,prev,occupied,regret,low,loss)
        af = check_assignment(anchor_rows,zones,prev,M,anchor)
        require(set(default)==set(anchor) and af[1]==df[1] and baseline_guard["anchor_audit"]==detail
                and sorted(set(anchor)-set(prev))==baseline_guard["anchor_admissions"]
                and af[4]<=sf[4] and af[5]<=sf[5] and (baseline_guard["anchor_D"],baseline_guard["anchor_R"])==(af[4],af[5]), "Clinical anchor differs")
        lost = sf[1]-f[1]
        n = roster._score_guard(by_id,prev,strict,chosen,low,loss,lost,counts)
        require(baseline_guard["raw_loss_score"] == baseline_guard["anchor_score_loss"] == lost//100
                and baseline_guard["n_low_ref"] == n and (baseline_guard["total_low_admitted"],baseline_guard["total_score_loss"]) == (low+n,loss+lost//100)
                and loss+lost//100 <= baseline_guard["cumulative_loss_limit"] == (low+n)//4, "Ordinary admission ledger differs")
        path = baseline_guard["candidate_path"]
        if default == anchor:
            require(path == "bounded_ordinary_score", "Original anchor path differs")
        elif path == "anchor_fixed_roster_flow":
            require((df[4],df[5]) == (af[4],af[5]), "Original anchor face differs")
        else:
            require(path in ("strict_fixed_roster","strict_fixed_roster_flow") and lost == 0
                    and dict(R=df[5],D=df[4],regret=baseline_guard["regret"]) in points, "Original strict path differs")
        horizon = min(clinical_cfg.horizon,59-tick)
        roster._guard(baseline_stats,clinical_cfg,default != anchor,horizon)
        require(baseline_stats["changed_vs_strict"] == (default != strict)
                and baseline_stats["budget_changed"] == (baseline_guard["regret"] != baseline_guard["ref_regret"])
                and baseline_stats["effective_horizon"] == horizon, "Baseline statistics differ")
        if sample:
            los._replay(scenario,design,clinical_cfg,model,wait_model,rows,prev,admitted,arrivals,(occupied,regret,low,loss),base_step,counts)
        low += n; loss += lost//100

        lower_n += len(default)-len(high); union_n += len(default)-len(union)
        ll, ul = cfg.match_budget_bp*lower_n//10000, cfg.match_budget_bp*union_n//10000
        slack = min(1,ll-lower_loss,ul-union_loss)
        considered = df[4]>0 and (df[5]>0 or bool(set(default)-set(prev)))
        require(slack>=0 and all(h[k]==v for k,v in dict(considered=considered,lower_occupied=lower_n,unprotected_occupied=union_n,
                    lower_limit=ll,unprotected_limit=ul,lower_loss_before=lower_loss,unprotected_loss_before=union_loss,match_slack=slack).items()), "Group matching credit differs")
        ld = ud = hm = um = 0
        accepted = False
        if considered:
            alt = h["alternate"]
            a = alt["assignment"]
            require(a.keys()==default.keys(), "Alternate roster differs")
            af2 = check_assignment(rows,zones,prev,M,a)
            require((af2[1],af2[4],af2[5])==(df[1],df[4],df[5])
                    and all(a[p]==b or zones[a[p]]!=zones[b] for p,b in prev.items())
                    and all(a[p]==b for p,b in prev.items() if zones[b]==by_id[p]["zone"])
                    and all(zones[a[p]]==by_id[p]["zone"] for p in union if zones[default[p]]==by_id[p]["zone"]), "Alternate changed protected identities or primary face")
            costs = _costs(scenario,rows,default,prev,admitted,tick,moves)
            basevals = _values(rows,zones,prev,default,pressure,costs,cfg)
            other = _values(rows,zones,prev,a,pressure,costs,cfg)
            require(basevals==h["default_values"]==alt["anchor"] and all(alt[k]==v for k,v in other.items())
                    and alt["status"]=="OPTIMAL" and alt["solver"] in ("fixed","equity_cp_sat"), "Reported independent objective differs")
            ld,ud = other["high_matches"]-basevals["high_matches"],other["protected_matches"]-basevals["protected_matches"]
            hm,um = other["high_moves"]-basevals["high_moves"],other["protected_moves"]-basevals["protected_moves"]
            require(0<=ld<=slack and 0<=ud<=slack and hm<=0 and um<=0 and other["objective"]<=basevals["objective"], "Realized groups exceeded the caps")
            require(basevals["lower_matches"]-other["lower_matches"]==ld and basevals["ordinary_matches"]-other["ordinary_matches"]==ud, "Complementary match deficits differ")
            accepted = other["objective"] < basevals["objective"]
            require(accepted or a==default, "Objective equality did not retain anchor")
            if sample:
                _certify_optimum(rows,zones,prev,default,pressure,costs,cfg,slack,basevals,other)
                counts["independent_equity_optima"]+=1
            require(chosen==(a if accepted else default), "Wrong equity acceptance")
            counts["protected_identity_checks"]+=1
            counts["group_cap_checks"]+=1
        else:
            require(h["default_assignment"] is h["default_values"] is h["alternate"] is None, "Unexpected candidate")
        if not accepted:
            ld = ud = hm = um = 0
        lower_loss += ld; union_loss += ud
        require(lower_loss<=ll and union_loss<=ul and all(h[k]==v for k,v in dict(accepted=accepted,lower_loss_delta=ld,
                unprotected_loss_delta=ud, high_moves_delta=hm,protected_moves_delta=um,lower_loss_after=lower_loss,unprotected_loss_after=union_loss).items()), "Group ledger or acceptance differs")
        require(all(stats["equity_"+k]==h[k] for k in ("considered","accepted","high_moves_delta")), "Equity statistics differ")
        exposure = sum(max(1,by_id[p]["remaining_est_steps"])*(100+pressure[zones[b]]) for p,b in chosen.items() if by_id[p]["zone"]!=zones[b])
        require(guard["forecast_cost"]==exposure and guard["candidate_path"]==("equity_face" if accepted else path), "Actual exposure or trace path differs")
        counts["decisions"]+=1;counts["fixed_roster_checks"]+=1;counts["anchor_cost_checks"]+=1
        counts["group_ledger_checks"]+=1;counts["accepted_alternates"]+=int(accepted)
    require((low,loss)==(run["metrics"]["low_admissions"],run["metrics"]["priority_loss_score"]), "Final admission ledger differs")
    histories=[s["guard"]["equity"] for s in run["trace"]]
    expected=dict(equity_considered=sum(h["considered"] for h in histories),equity_accepted=sum(h["accepted"] for h in histories),
                  same_state_high_saved=-sum(h["high_moves_delta"] for h in histories),same_state_protected_saved=-sum(h["protected_moves_delta"] for h in histories),
                  lower_match_loss=lower_loss,unprotected_match_loss=union_loss)
    expected.update({k+"_steps":sum(s["solver_stats"][k] for s in run["trace"]) for k in ("changed_vs_strict","validation_checked","validation_rejected")})
    require(all(run["metrics"][k]==v for k,v in expected.items()), "Final group trace metrics differ")
    counts["trajectories"]+=1


def _summary(runs):
    columns = {r["method"]: (*METRICS, *EXTRA) for r in runs}
    return los._summarize(runs, columns)


def _group_summary(runs):
    result = {}
    for name in sorted({r["method"] for r in runs}):
        rows = [r["group_metrics"] for r in runs if r["method"] == name]
        result[name] = {}
        for key in GROUP_KEYS:
            values = [r[key] for r in rows if r[key] is not None]
            result[name][key] = mean(values) if values else None
    return result


def _scopes(result, scenarios):
    runs = result["runs"]
    return {"overall": runs,
            "heavy": [r for r in runs if scenarios[r["scenario"]]["level"] in ("high", "surge")],
            "surge": [r for r in runs if scenarios[r["scenario"]]["level"] == "surge"]}


def independent_selection(result, scenarios, runner):
    """Reconstruct each candidate's point tests and rank within each credit class."""
    scopes = _scopes(result, scenarios)
    tables = {k: _summary(rows) for k, rows in scopes.items()}
    groups = {k: _group_summary(rows) for k, rows in scopes.items()}
    seeds = sorted({s["seed"] for s in scenarios.values()})
    require(len(seeds) == 12, "Unexpected number of development clusters")
    halves = [_group_summary([r for r in scopes["surge"] if scenarios[r["scenario"]]["seed"] in part])
              for part in (seeds[:6], seeds[6:])]
    clinical, risk = runner.CLINICAL, runner.RISK
    high_rate, lower_rate = "current_high_move_rate", "current_lower_matching_rate"
    su, sg = tables["surge"], groups["surge"]
    recovery_needed = sg[risk][lower_rate] < sg[clinical][lower_rate] - .005
    candidates = {}
    for name in runner.RULES:
        checks = {ref: {scope: los._quality(table[name], table[ref]) for scope, table in tables.items()}
                  for ref in (clinical, risk)}
        group_checks = {}
        for scope, table in groups.items():
            gates = {}
            for group in GROUPS:
                key = group + "_matching_rate"
                gates[group + "_match"] = table[name][key] >= table[clinical][key] - .005
            for group in ("current_high", "protected"):
                key = group + "_move_rate"
                for ref in (risk, clinical):
                    gates[group + "_move_vs_" + ref] = table[name][key] <= 1.05 * table[ref][key]
            group_checks[scope] = gates
        safe = all(all(row.values()) for ref in (*checks.values(), group_checks) for row in ref.values())
        high = 1 - sg[name][high_rate] / sg[risk][high_rate]
        movement = 1 - su[name][los.MOVE] / su[clinical][los.MOVE]
        wait = 1 - su[name][los.WAIT] / su[runner.PRIOR][los.WAIT]
        lower = sg[name][lower_rate] - sg[risk][lower_rate]
        recovered = lower >= (.005 if recovery_needed else -.005)
        half = [1 - table[name][high_rate] / table[risk][high_rate] for table in halves]
        reliable = safe and recovered and wait >= .01
        candidates[name] = dict(safe=safe, checks=checks, group_checks=group_checks,
                                high_move_reduction=high, total_move_reduction_vs_clinical=movement,
                                retained_wait_vs_prior=wait, lower_match_change_vs_risk=lower,
                                lower_recovery=recovered, half_high_moves=half,
                                qualified=reliable and high >= .05 and movement >= .02 and min(half) >= 0,
                                directional=reliable and high > 0 and movement > 0)
    keys = ("safe", "qualified", "directional", "high_move_reduction",
            "total_move_reduction_vs_clinical", "retained_wait_vs_prior")
    ordered = sorted(candidates, key=lambda n: (*[candidates[n][k] for k in keys], n), reverse=True)
    chosen = ordered[0]
    safe = [n for n in ordered if candidates[n]["safe"]]
    return dict(chosen=chosen, qualified=candidates[chosen]["qualified"],
                best_zero=next((n for n in safe if runner.RULES[n].match_budget_bp == 0), None),
                best_credit=next((n for n in safe if runner.RULES[n].match_budget_bp > 0), None),
                candidates=candidates, tables=tables, group_tables=groups, recovery_needed=recovery_needed)


def _authenticate(stage, d, bundle, plan, runner):
    dev = stage == "development"
    require(stage in runner.SPECS and json.loads(json.dumps(plan)) == load(OUT/"protocol.json")
            and plan["design"] == d and plan["source_sha256"] == runner.source_hashes()
            and all(digest(Path(__file__).with_name(k)) == v for k,v in plan["source_sha256"].items())
            and plan["controls"] == list(runner.CONTROLS)
            and plan["rules"] == {n: asdict(c) for n,c in runner.RULES.items()}
            and plan["margins"] == runner.first.MARGINS
            and plan["high_move_target"] == runner.HIGH_MOVE_TARGET == .05
            and plan["total_move_retain"] == runner.TOTAL_MOVE_RETAIN == .02
            and plan["wait_retain"] == runner.WAIT_RETAIN == .01
            and plan["group_match_margin"] == runner.MATCH_MARGIN == -.005, "Protocol or source drift")
    for k, file in (("protocol", "protocol"), ("selection", "selection"),
                    ("validation", "confirmation_validation"), ("result", "confirmation")):
        require(plan[f"previous_{k}_sha256"] == digest(previous.OUT / f"{file}.json"), "Previous evidence changed")
    prior = load(previous.OUT/"confirmation_validation.json")
    require(prior["status"] == "passed" and prior["result_sha256"] == plan["previous_result_sha256"]
            and prior["protocol_sha256"] == plan["previous_protocol_sha256"]
            and prior["selection_sha256"] == plan["previous_selection_sha256"]
            and load(previous.OUT/"selection.json")["chosen"] == runner.RISK, "Prior risk confirmation differs")
    prediction_path = runner.churn.los.PREDICTION
    prediction = load(prediction_path)
    require(plan["prediction_selection_sha256"] == digest(prediction_path)
            and prediction["selected"] == bundle.selected
            and digest(los.OUT/"los_bundle.joblib") == prediction["bundle_sha256"], "Frozen LOS bundle differs")
    beds, seeds, layout, levels = runner.SPECS[stage]
    spec = dict(beds=list(beds), seeds=list(seeds), layout=layout, loads=list(levels))
    require(spec == plan["stages"][stage] and len(beds)*len(seeds)*len(levels) ==
            {"development":96, "confirmation":192, "capacity_sensitivity":16}[stage], "Scenario grid differs")
    choice = None
    names = list(runner.CONTROLS)
    if dev:
        names.extend(runner.RULES)
    else:
        choice = runner.gate()
        require(choice["chosen"] in runner.RULES and choice["qualified"] == choice["candidates"][choice["chosen"]]["qualified"],
                "Selection is invalid")
        for key in ("chosen", "best_zero", "best_credit"):
            if choice[key] is not None and choice[key] not in names:
                require(choice[key] in runner.RULES, "Unknown selected policy")
                names.append(choice[key])
    profiles = verify_cohort(stage, plan, choice)
    hashes, lookup = los._grid(profiles, d, bundle, spec)
    manifest = dict(protocol_sha256=digest(OUT/"protocol.json"), source_sha256=plan["source_sha256"],
                    selection_sha256=None if dev else digest(OUT/"selection.json"), methods=names,
                    scenarios=hashes, archived_controls=plan["previous_result_sha256"] if dev else None)
    result = load(OUT/f"{stage}.json")
    require(result["manifest"] == manifest and result["stage"] == stage and result["methods"] == names,
            "Equity manifest differs")
    scenarios = {}
    for record in result["scenarios"]:
        sid, s = record["id"], record["scenario"]
        s["zones"] = {int(k):v for k,v in s["zones"].items()}
        require(sid not in scenarios and hashes[sid] == record["sha256"] == scenario_digest(s),
                "Scenario is repeated or differs from reconstructed grid")
        ids = {p["profile_id"] for p in s["patients"].values()}
        require(len(ids) == len(s["patients"]) and ids <= lookup.keys(), "Repeated or unknown profile")
        scenarios[sid] = s
    pairs = {(sid, name) for sid in hashes for name in names}
    require(scenarios.keys() == hashes.keys() and len(result["runs"]) == len(pairs)
            and {(r["scenario"], r["method"]) for r in result["runs"]} == pairs, "Incomplete paired grid")
    archived = {}
    if dev:
        old = load(previous.OUT/"confirmation.json")
        require(all(old["manifest"]["scenarios"].get(sid) == sha for sid,sha in hashes.items()),
                "Ninth-cohort scenario differs")
        archived = {(r["scenario"], r["method"]):r for r in old["runs"]
                    if r["scenario"] in hashes and r["method"] in runner.CONTROLS}
        require(len(archived) == len(hashes)*len(runner.CONTROLS), "Missing archived controls")
    return result, scenarios, lookup, archived, choice


def _bootstrap(lookup, clusters, draws, name, ref, columns, key):
    """Resample paired, complete scenario averages within event-seed clusters."""
    out = {}
    for metric in columns:
        values = []
        for ids in clusters:
            pairs = [(lookup[sid,name][key].get(metric), lookup[sid,ref][key].get(metric)) for sid in ids]
            valid = [p for p in pairs if None not in p]
            if not valid:
                break
            values.append([mean(column) for column in zip(*valid)])
        if len(values) != len(clusters):
            continue
        a, b = np.array(values).T
        diff = a - b
        sample = diff[draws].mean(axis=1)
        lower, upper, lo, hi = np.quantile(sample, [.05,.95,.025,.975]).tolist()
        row = dict(candidate_mean=float(a.mean()), reference_mean=float(b.mean()),
                   difference=float(diff.mean()), lower_95=lower, upper_95=upper, ci95=[lo,hi])
        if metric == los.MOVE or metric.endswith("_move_rate"):
            denominators = b[draws].mean(axis=1)
            if np.all(denominators > 0):
                row.update(ratio=float(a.mean()/b.mean()),
                           ratio_upper_95=float(np.quantile(a[draws].mean(axis=1)/denominators, .95)))
        out[metric] = row
    return out


def _interval_checks(pair):
    return dict(matching=pair["matching_rate"]["lower_95"] >= -.005,
                admission=pair["admission_rate"]["lower_95"] >= -.005,
                high_wait=pair["high_mean_wait_h"]["upper_95"] <= .10,
                high_6h=pair["high_6h_rate"]["lower_95"] >= -.01,
                moves=pair[los.MOVE]["ratio_upper_95"] <= 1.05,
                tail=pair["p90_wait_h"]["upper_95"] <= 1.,
                dynamic_high_wait=pair["dynamic_high_wait_h_per_applicant"]["upper_95"] <= .05,
                weighted_wait=pair[los.WAIT]["upper_95"] <= .10,
                low_tail=pair["low_p90_wait_h"]["upper_95"] <= 1.)


def independent_statistics(result, scenarios, chosen, runner):
    clinical, risk = runner.CLINICAL, runner.RISK
    lookup = {(r["scenario"],r["method"]): r for r in result["runs"]}
    scopes, quality, group_quality = {}, {}, {}
    seeds = sorted({s["seed"] for s in scenarios.values()})
    draws = np.random.default_rng(20261222).integers(len(seeds), size=(50000,len(seeds)))
    for label, runs in _scopes(result, scenarios).items():
        included = {r["scenario"] for r in runs}
        clusters = [[sid for sid in included if scenarios[sid]["seed"] == seed] for seed in seeds]
        require(min(map(len,clusters)) > 0 and len(set(map(len,clusters))) == 1, "Unbalanced bootstrap clusters")
        pairs, groups = {}, {}
        for ref in result["methods"]:
            if ref == chosen:
                continue
            pairs[ref] = _bootstrap(lookup, clusters, draws, chosen, ref, PAIR_METRICS, "metrics")
            groups[ref] = _bootstrap(lookup, clusters, draws, chosen, ref, GROUP_KEYS, "group_metrics")
        scopes[label] = dict(summary=_summary(runs), group_summary=_group_summary(runs),
                             comparisons=pairs, group_comparisons=groups)
        quality[label] = {n:_interval_checks(pairs[n]) for n in runner.CONTROLS}
        gates = {g+"_match":groups[clinical][g+"_matching_rate"]["lower_95"] >= -.005 for g in GROUPS}
        for g in ("protected","current_high"):
            for ref in (clinical,risk):
                gates[g+"_move_vs_"+ref] = groups[ref][g+"_move_rate"]["ratio_upper_95"] <= 1.05
        group_quality[label] = gates
    s = scopes["surge"]
    high = s["group_comparisons"][risk]["current_high_move_rate"]
    low = s["group_comparisons"][risk]["current_lower_matching_rate"]
    total = s["comparisons"][clinical][los.MOVE]
    wait = s["comparisons"][runner.PRIOR][los.WAIT]
    lower = "current_lower_matching_rate"
    needs = s["group_summary"][risk][lower] < s["group_summary"][clinical][lower] - .005
    recovered = (low["difference"] >= .005 and low["lower_95"] > 0) if needs else low["lower_95"] >= -.005
    acceptance = dict(high_move_reduction=high["upper_95"] < 0,
                      practical_high=high["difference"] <= -.05 * high["reference_mean"],
                      total_move_reduction=total["upper_95"] < 0,
                      retained_total_moves=total["difference"] <= -.02 * total["reference_mean"],
                      retained_wait=wait["upper_95"] < 0 and wait["difference"] <= -.01 * wait["reference_mean"],
                      lower_recovery_needed=needs, lower_match_recovered=recovered,
                      quality=quality, group_quality=group_quality)
    return dict(chosen=chosen, scopes=scopes, acceptance=acceptance,
                seed_clusters=len(seeds), bootstrap_draws=len(draws))


def _audit_run(s, r, d, runner, model, wait, first_seed, counts, lookup, archived):
    name = r["method"]
    if (r["scenario"],name) in archived:
        require({k:v for k,v in r.items() if k != "group_metrics"} == archived[r["scenario"],name],
                "Archived control trajectory differs")
        roster.check_metrics(s, r)
        counts["trajectories"] += 1
        counts["decisions"] += len(r["trace"])
        counts["archived_controls_recomputed"] += 1
    elif name == runner.BASE:
        roster.audit_control(s, r, d, model._legacy, wait, first_seed, counts)
    elif name == runner.PRIOR:
        roster.audit_roster(s, r, d, runner.churn.los.prior.RULES[name], model, wait, first_seed, counts)
    elif name == runner.CLINICAL:
        los._audit(s, r, d, runner.churn.los.RULES[name], model, wait, first_seed, counts, lookup)
    elif name == runner.RISK:
        previous.audit_churn(s, r, d, runner.churn.RULES[name], model, wait, counts, first_seed)
    else:
        audit_equity(s, r, d, runner.RULES[name], model, wait, first_seed, counts, lookup)
    metrics = independent_group_metrics(s, r)
    require(metrics == r["group_metrics"] and metrics["current_high_moves"] == r["metrics"]["high_score_moves"]
            and metrics["current_high_moves"] + metrics["current_lower_moves"] == r["metrics"]["moves"]
            and metrics["protected_moves"] + metrics["unprotected_moves"] == r["metrics"]["moves"],
            "Realized group metrics differ")
    counts["group_metrics_recomputed"] += 1


def _initialize_auditor():
    global _model, _wait
    _model = roster.load_training_forecast_v2()
    _wait = load(roster.FIFTH.parent/"protocol.json")["forecast"]


def _audit_scenario(job):
    import run_equity_refinement as runner
    stage, sid, s, runs, d, first_seed, lookup, archived = job
    counts = {}
    for run in runs:
        name = run["method"]
        counts[name] = Counter()
        try:
            _audit_run(s, run, d, runner, _model, _wait, first_seed, counts[name], lookup, archived)
        except Exception as exc:
            raise AssertionError(f"{stage} / {sid} / {name}: {exc}") from exc
    return counts


def _audit_grid(stage, result, scenarios, d, lookup, archived, start):
    workers = min(6, max(1, int(os.environ.get("EQUITY_AUDIT_WORKERS", "6"))))
    counters = {n:Counter() for n in result["methods"]}
    first_seed = min(s["seed"] for s in scenarios.values())
    grouped = {sid:[] for sid in scenarios}
    for run in result["runs"]:
        grouped[run["scenario"]].append(run)

    def jobs():
        for sid, s in scenarios.items():
            local = {p["profile_id"]:lookup[p["profile_id"]] for p in s["patients"].values()}
            controls = {(sid,n):archived[sid,n] for n in counters if (sid,n) in archived}
            yield stage, sid, s, grouped[sid], d, first_seed, local, controls

    def collect(results):
        for i, counts in enumerate(results, 1):
            require(counts.keys() == counters.keys(), "Incomplete scenario audit")
            for name, stats in counts.items():
                counters[name].update(stats)
            if i % 8 == 0:
                print("Verified", stage, i, "/", len(scenarios), "scenarios", round(perf_counter()-start,1), "s", flush=True)

    if workers == 1:
        _initialize_auditor()
        collect(map(_audit_scenario, jobs()))
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_initialize_auditor) as pool:
            collect(pool.map(_audit_scenario, jobs()))
    return counters


def audit_stage(stage, d, bundle, plan):
    import run_equity_refinement as runner
    start = perf_counter()
    result, scenarios, lookup, archived, choice = _authenticate(stage, d, bundle, plan, runner)
    counters = _audit_grid(stage, result, scenarios, d, lookup, archived, start)
    require(_summary(result["runs"]) == result["summary"] and _group_summary(result["runs"]) == result["group_summary"],
            "Independent summaries differ")
    decisions = sum(s["horizon"] for s in scenarios.values())
    for name, c in counters.items():
        require(c["trajectories"] == c["group_metrics_recomputed"] == len(scenarios)
                and c["decisions"] == decisions, "Incomplete verification")
        if name in runner.RULES:
            require(c["group_ledger_checks"] == c["fixed_roster_checks"] == decisions
                    and c["independent_equity_optima"] > 0 and c["decision_replays"] > 0,
                    "Incomplete independent equity checks")
    manifest = result["manifest"]
    total = sum(counters.values(), Counter())
    report = dict(status="passed", stage=stage, scenarios=len(scenarios), profiles_available=len(lookup),
                  by_method=counters, **total, protocol_sha256=manifest["protocol_sha256"],
                  selection_sha256=manifest["selection_sha256"], verifier_sha256=digest(Path(__file__)),
                  result_sha256=digest(OUT/f"{stage}.json"), cohort_audit_sha256=digest(OUT/"cohort_audit.json"))
    if stage == "development":
        choice = independent_selection(result, scenarios, runner)
        require(choice == runner.select(result, scenarios), "Recomputed selection differs")
        report["selection_recomputed"] = choice
    else:
        stats = independent_statistics(result, scenarios, choice["chosen"], runner)
        require(stats == runner.analyze(result, scenarios, choice["chosen"]), "Independent confirmation statistics differ")
        report["acceptance_recomputed"] = stats["acceptance"]
        report["primary_pairs_recomputed"] = {
            label:{ref:{**{k:table["comparisons"][ref][k] for k in (los.WAIT,los.MOVE)},
                        **{k:table["group_comparisons"][ref][k] for k in GROUP_KEYS if k.endswith("_rate")}}
                   for ref in runner.CONTROLS}
            for label, table in stats["scopes"].items()}
    report["audit_seconds"] = perf_counter() - start
    print("Verified", stage, len(scenarios), "scenarios", dict(total), flush=True)
    return result, scenarios, report

