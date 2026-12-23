"""Independently verify the fixed-roster churn refinement's decisions and manifests."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from hashlib import file_digest
import json
from pathlib import Path
from statistics import mean
from time import perf_counter
import zipfile

import numpy as np

import prepare_los_cohorts as cohorts
import verify_clinical_los_schedule as los_audit
import verify_multistage_roster as roster_audit
import clinical_los_policy as clinical
from evaluation import check_assignment, scenario_digest, state_rows
from multistage_policy import visible_features
from clinical_los_policy import visible_los
from run_stability_benchmark import HIGH, pressure_for
from stability_model import priority_cutoff
from verify_experiment import close, require


OUT = cohorts.base.ROOT / "output/icu_churn_refinement"
DEVELOPMENT = cohorts.OUTPUT / "sealed_test_profiles.json"
TEST = OUT / "sealed_test_profiles.json"
BOUNDS = (*cohorts.BOUNDARIES, 26500)


def load(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify_cohort_manifest(stage, *, selection_validated=False):
    """Check source directory checksums, original exclusions and all eight prior manifests.

    Confirmation may open the ninth patient pool only after the separate frozen
    development selection has been verified by the caller.
    """
    require(stage == "development" or selection_validated, "Confirmation selection was not validated")
    audit = load(OUT / "cohort_audit.json")
    prev = load(cohorts.OUTPUT / "cohort_audit.json")
    require(audit["schema_version"] == 1 and audit["prior_los_audit_sha256"] == digest(cohorts.OUTPUT / "cohort_audit.json")
            and audit["prior_los_files"] == prev["files"] and audit["prior_groups"] == prev["groups"],
            "Predecessor manifest differs")
    require(audit["disjoint_subjects"] and audit["original_exclusions_applied"] and audit["uses_no_post_h24_predictors"]
            and audit["exact_eighth_reconstruction"] and audit["prior_first_seven_cohort_hash_chain_verified"],
            "Independent cohort verification evidence missing")
    require(audit["candidate_rank_start"] == 23501 and audit["candidate_rank_end"] == 26500
            and audit["complete"] + audit["incomplete"] == audit["candidate_count"] == 3000
            and audit["clinical_hours"] == prev["clinical_hours"] == list(range(24,37,2))
            and audit["profile_id_prefix"] == "CH", "Ninth candidate frame differs")
    require(audit["lab_scan"]["stopped_at_prefix_boundary"] and audit["vital_scan"]["stopped_at_prefix_boundary"]
            and audit["source_archive"] == prev["source_archive"] == cohorts.base.ARCHIVE.name
            and audit["source_members"] == prev["source_members"], "Source extraction boundaries differ")
    with zipfile.ZipFile(cohorts.base.ARCHIVE) as archive:
        for item in audit["source_members"].values():
            source = archive.getinfo(item["member"])
            require(source.CRC == item["zip_crc32"] and source.file_size == item["zipped_member_uncompressed_bytes"],
                    "Source ZIP directory CRC32 or member size differs")
        excluded, exclusion_meta = cohorts.base.excluded_subjects()
        require(exclusion_meta == audit["exclusions"] == prev["exclusions"] and len(excluded) == 202,
                "Original exclusion records differ")
        if selection_validated:
            # Defer access to raw stay records until after frozen selection, too.
            source = archive.getinfo(audit["source_members"]["icustays"]["member"])
            stats = Counter()
            selected = cohorts.base.choose_stays(archive, source, excluded, BOUNDS[-1], stats)
            subjects = list(selected)
            require(len(subjects) == len(set(subjects)) == BOUNDS[-1] and not set(subjects) & excluded
                    and subjects == sorted(subjects), "Candidate frame or exclusions differ")
            for key, value in stats.items():
                if key != "candidate_distinct_subjects":
                    require(value == audit["selection_counts"][key] == prev["selection_counts"][key],
                            "Stay selection population differs")
    for index, group in enumerate(prev["groups"]):
        begin, end = BOUNDS[index] + 1, BOUNDS[index + 1]
        require(group["candidate_rank_start"] == begin and group["candidate_rank_end"] == end
                and group["complete"] + group["incomplete"] == end - begin + 1,
                "Earlier candidate ranges differ")
        if index < 7:
            require(group["exact_previous_reconstruction"] and group["previous_sha256"] == digest(cohorts.PRIOR[index]),
                    "Earlier cohort fingerprint differs")
    for name, entry in prev["files"].items():
        require(digest(cohorts.OUTPUT / f"{name}.json") == entry["sha256"], "Earlier LOS profile file differs")

    path = DEVELOPMENT if stage == "development" else TEST
    entry = (prev if stage == "development" else audit)["files"][path.stem]
    require(digest(path) == entry["sha256"], "Actual cohort fingerprint differs")
    payload = load(path)
    meta, profiles = payload["metadata"], payload["profiles"]
    keys = meta["feature_keys"]
    expected_keys = sorted(["age","sex","admission_type","hospital_days_before_icu","ed_hours_before_icu"]
                           + [f"lab_{name}_{agg}" for name in cohorts.LAB_SPECS for agg in ("min","max","last")]
                           + [f"vital_{name}_{agg}" for name in cohorts.VITAL_LIMITS for agg in ("min","max","last")])
    require(meta["split"] == path.stem and meta["clinical_hours"] == audit["clinical_hours"]
            and len(profiles) == meta["profiles"] == entry["count"] and keys == expected_keys and len(keys) == 113
            and len(set(keys)) == len(keys), "Profile schema or count differs")
    seen = set()
    coverage = Counter()
    prefix = "LOS" if stage == "development" else "CH"
    for index, profile in enumerate(profiles, 1):
        require(set(profile) == {"profile_id", "zone", "scores", "residual_hours", "features"}
                and profile["profile_id"] == f"{prefix}{index:04d}" and profile["profile_id"] not in seen
                and len(profile["scores"]) == 7 and all(type(v) is int and 0 <= v <= 12 for v in profile["scores"])
                and profile["residual_hours"] > 0 and sorted(profile["features"]) == keys,
                "Invalid cohort profile or exported identifiers")
        seen.add(profile["profile_id"])
        coverage.update(k for k,v in profile["features"].items() if v is not None)
    require({k: coverage[k] for k in keys} == meta["feature_nonmissing_counts"]
            and all(coverage[k] == len(profiles) for k in ("lab_platelet_min", "lab_bilirubin_max", "lab_creatinine_max")),
            "Feature coverage differs")
    return profiles


def visible_state(scenario, design, rows, previous, admitted, tick):
    """Independently test observed prefixes by perturbing unseen outcomes."""
    visible_features(rows, scenario["patients"], design, admitted, previous, tick)
    visible_los(rows, scenario["patients"])
    changed = {}
    for patient, rec in scenario["patients"].items():
        if rec["arrival"] > tick:
            continue
        n = tick - rec["arrival"] + 1
        changed[patient] = dict(rec, scores=rec["scores"][:n] + [(v + 5) % 13 for v in rec["scores"][n:]],
                                service_steps=1000 + rec["service_steps"], profile_id="redacted")
    other = state_rows({"patients": changed}, tick, previous, admitted)
    visible_features(other, changed, design, admitted, previous, tick)
    visible_los(other, changed)
    require(rows == other, "Hidden outcomes or requests changed visible state")
    require(all(not {"service_steps", "profile_id", "residual_hours", "scores"}.intersection(r) for r in rows),
            "Hidden outcome fields present in visible state")
    return rows


def _alternate_exposure(rows, scenario, prev, assignment, admitted, tick, move_counts, pressure):
    by_id = {r["pid"]:r for r in rows}
    exposure = 0
    for patient, bed in assignment.items():
        row = by_id[patient]
        age = tick - admitted[patient] if patient in prev else 0
        if row["zone"] != scenario["zones"][bed]:
            cdf = np.interp(age + np.arange(12), scenario["los_knots"], row["clinical_cdf"])
            survivors = (1-cdf)/(1-cdf[0]) if cdf[0] < 1 else np.array([1.] + [0.] * 11)
            exposure += round(100 * float(sum(survivors))) * (100 + pressure[scenario["zones"][bed]])
        if patient in prev and bed != prev[patient]:
            exposure += 10000 * (min(3, move_counts[patient]) + (age <= 3))
    return exposure


def _release_probability(knots, cdf, age, horizon):
    base=np.interp(age,knots,cdf)
    future=np.interp(age+horizon,knots,cdf)
    return float(np.clip((future-base)/(1-base),0.,1.)) if base<1. else float(horizon>0)


def _dynamic_pressure(rows, scenario, prev, default, admitted, tick, arrivals, model, design, base_pressure):
    from multistage_forecast_v2 import arrival_mean

    zones=scenario["zones"]
    caps=Counter(zones.values())
    unplaced=Counter(r["zone"] for r in rows if r["pid"] not in default)
    distribution=design["development_zone_counts"]
    total=sum(distribution.values())
    horizon=min(6,max(0,59-tick))
    future=arrival_mean(arrivals,len(zones),horizon,model)
    release=Counter()
    for r in rows:
        p=r["pid"]
        if p in default:
            age=tick-admitted[p] if p in prev else 0
            release[zones[default[p]]]+=_release_probability(scenario["los_knots"],r["clinical_cdf"],age,horizon)
    return {g:min(700,base_pressure.get(g,0)+round(100*max(0,unplaced[g]+future*distribution.get(g,0)/total-release[g])/caps[g]))
            for g in caps}


def _better(candidate, baseline, extra):
    eps = 1e-8
    return (candidate["moves"] < baseline["moves"] - eps
            and candidate["queue_value"] <= baseline["queue_value"] + eps
            and candidate["initial_high_wait"] <= baseline["initial_high_wait"] + eps
            and candidate["current_high_wait"] <= baseline["current_high_wait"] + eps
            and candidate["new_admissions"] >= baseline["new_admissions"] - eps
            and candidate["mismatch"] <= baseline["mismatch"] + extra + .0025*baseline["occupied"] + eps)


def _window_recourse(candidate, guard, rows, scenario, prev, admitted, tick, path, clinical_cfg,
                     design, wait_model, arrivals, regret, low, loss, queue_occupied, queue_regret, budget_bp):
    """Rebuild two deferral opportunities followed by strict budgeted restoration."""
    from churn_roster_solver import solve_fixed_roster
    from multistage_policy import METRICS, one_period
    from multistage_policy_v2 import waiting_policy, legacy_waiting_cost

    zones,M = scenario["zones"],scenario["move_budget"]
    pressure = pressure_for(scenario,design)
    assignment = candidate["assignment"]
    result = one_period(rows,zones,prev,assignment,pressure)
    outcome_admitted = dict(admitted)
    outcome_admitted.update({p:tick for p in assignment.keys()-prev.keys()})
    policy = waiting_policy(pressure,guard["cumulative_occupied"],regret+candidate["regret"],
                            low+candidate["n_low"],loss+candidate["score_loss"])
    patients=path["patients"]
    queue_regret+=candidate["regret"]
    arrival_history=list(arrivals)
    allow_deferral=True
    for offset in range(1,clinical_cfg.horizon+1):
        h=tick+offset
        current={p:b for p,b in assignment.items() if outcome_admitted[p]+patients[p]["service_steps"]>h}
        observed=state_rows(path,h,current,outcome_admitted)
        visible_features(observed,patients,design,outcome_admitted,current,h)
        arrival_history.append(sum(r["arrival"]==h and r["pid"] not in current for r in observed))
        legacy_waiting_cost(observed,current,outcome_admitted,h,wait_model,zones,arrival_history)
        previous_regret=policy.total_regret
        assignment=policy(observed,zones,current,M)
        audit=policy.last_audit
        f=check_assignment(observed,zones,current,M,assignment)
        queued=len(observed)>len(zones)
        queue_occupied+=len(assignment) if queued else 0
        amount=max(0,min(budget_bp*queue_occupied//10000-queue_regret,audit["cumulative_limit"]-previous_regret,1))
        cap=min(audit["locked_mismatch"],audit["minimum_mismatch"]+amount,f[4]+1)
        if not (allow_deferral and queued and offset<=2 and f[5]>0 and cap>f[4]):
            allow_deferral=False
        else:
            alternative=solve_fixed_roster(observed,zones,current,assignment,M,cap,pressure,[],outcome_admitted,h,{},risk_tie=False)
            other=alternative["assignment"]
            actual=check_assignment(observed,zones,current,M,other)
            by_id={r["pid"]:r for r in observed}
            require(other.keys()==assignment.keys() and actual[4]<=cap and actual[5]<=f[5]
                    and all(other[p]==b for p,b in current.items() if zones[b]==by_id[p]["zone"])
                    and all(zones[other[p]]==by_id[p]["zone"] for p,b in assignment.items()
                            if zones[b]==by_id[p]["zone"] and max(by_id[p]["score"],by_id[p]["initial_score"])>=HIGH),
                    "Forecast window alternative violated protected roster or capacity")
            if actual[5]<f[5]:
                assignment=other
                extra=max(0,actual[4]-audit["minimum_mismatch"])
                queue_regret+=extra
                policy.total_regret=previous_regret+extra
                require(queue_regret<=budget_bp*queue_occupied//10000 and policy.total_regret<=audit["cumulative_limit"],
                        "Forecast window exceeded accrued budgets")
            else:
                allow_deferral=False
        value=one_period(observed,zones,current,assignment,pressure)
        for metric in METRICS[:-1]:
            result[metric]+=value[metric]
        result["terminal_wait"]=value["terminal_wait"]
        outcome_admitted.update({p:h for p in assignment.keys()-current.keys()})
    return result


def _sample_values(rows, scenario, prev, admitted, tick, arrivals, default, alternate, guard,
                   design, model, wait_model, clinical_cfg, regret, low, loss, count, seed,
                   churn_cfg, queue_occupied, queue_regret):
    """Reconstruct the actual shared random worlds from independent inverse CDF draws."""
    from multistage_forecast_v2 import sample_paths
    from multistage_policy import mean_value
    from multistage_policy_v2 import rollout

    horizon = min(clinical_cfg.horizon, 59-tick)
    zones = scenario["zones"]
    paths = sample_paths(rows, prev, admitted, tick, arrivals, horizon, count, seed, model, beds=len(zones))
    rng = np.random.default_rng(seed)
    grid = np.arange(scenario["los_knots"][-1] + 1)
    for row in sorted(rows, key=lambda r: (r["rank"], r["pid"])):
        patient = row["pid"]
        age = tick - admitted[patient] if patient in prev else 0
        cdf = np.interp(grid, scenario["los_knots"], row["clinical_cdf"])
        u = rng.random(count)
        if count > 1:
            u = (rng.permutation(count)+u)/count
        durations = np.searchsorted(cdf, cdf[age]+(1-cdf[age])*u, side="right")
        for world, duration in zip(paths, durations):
            world["patients"][patient]["service_steps"] = int(duration)
    cfg = replace(clinical_cfg, horizon=horizon)
    values = []
    for index,plan in enumerate((default, alternate)):
        f = check_assignment(rows, zones, prev, scenario["move_budget"], plan)
        candidate = dict(assignment=plan, R=f[5], D=f[4], regret=max(0,f[4]-guard["minimum_mismatch"]),
                         n_low=guard["n_low_ref"], score_loss=(guard["priority_optimum"]-f[1])//100)
        if index and churn_cfg.window:
            results=[_window_recourse(candidate,guard,rows,scenario,prev,admitted,tick,path,cfg,
                                      design,wait_model,arrivals,regret,low,loss,queue_occupied,queue_regret,churn_cfg.queue_budget_bp)
                     for path in paths]
        else:
            results=[rollout(candidate,guard,rows,zones,prev,admitted,tick,scenario["move_budget"],
                             pressure_for(scenario,design),design,path,cfg,regret,low,loss,wait_model,arrivals)
                     for path in paths]
        values.append(mean_value(results))
    return values


def audit_churn(scenario, run, design, cfg, model, wait_model, counts, first_seed=None):
    """Audit every realized decision, reconstructing strict and clinical anchor in its own state."""
    roster_audit.check_metrics(scenario, run)
    zones, M = scenario["zones"], scenario["move_budget"]
    clinical_cfg = clinical.ClinicalConfig(cost_horizon=48)
    pressure = pressure_for(scenario, design)
    occupied = regret = low = loss = queue_regret = queue_occupied = 0
    window_until = -1
    arrivals = []
    replayed_accepted = False
    for tick, rows, prev, admitted, moves, _, _, step in roster_audit.states(scenario,run):
        visible_state(scenario, design, rows, prev, admitted, tick)
        arrivals.append(sum(r["arrival"] == tick and r["pid"] not in prev for r in rows))
        chosen, guard, stats = step["assignment"], step["guard"], step["solver_stats"]
        h = guard["churn"]
        default = h["default_assignment"] if h["considered"] else chosen
        df = check_assignment(rows, zones, prev, M, default)
        f = check_assignment(rows, zones, prev, M, chosen)
        by_id = {r["pid"]:r for r in rows}
        require(f == step["f"] and (cfg.admission_epsilon is not None or (set(chosen) == set(default) and f[1] == df[1])),
                "Actual fixed roster or reported objectives differ")

        # Rebuild the original clinical guard, then independently reconstruct
        # its pressure reference and weighted waiting anchor on the realized state.
        baseline_guard = dict(guard)
        del baseline_guard["churn"]
        baseline_guard.update(regret=h["default_regret"], cumulative_regret=regret+h["default_regret"],
                              credit=occupied+len(default)-100*(regret+h["default_regret"]),
                              forecast_cost=h["default_forecast_cost"], candidate_path=h["default_path"],
                              raw_loss_score=h["default_score_loss"],total_score_loss=loss+h["default_score_loss"])
        baseline_step = dict(step, assignment=default, f=df, guard=baseline_guard,
                             priority_loss=100*h["default_score_loss"])
        _, strict, sf, points = roster_audit._physical(scenario, rows, prev, pressure, baseline_step,
                                                      occupied, regret, False, counts)
        require(baseline_guard["frontier"] == points and baseline_guard["n"] == len(default)
                and (baseline_guard["ref_D"],baseline_guard["ref_R"],baseline_guard["ref_regret"]) ==
                (sf[4],sf[5],points[0]["regret"]), "Same-state strict frontier differs")
        anchor_rows = [dict(r) for r in rows]
        los_audit._cost(anchor_rows, scenario, design, clinical_cfg, model, wait_model, prev, admitted, tick, arrivals)
        anchor, detail = roster_audit._waiting(anchor_rows, scenario, design, prev, occupied, regret, low, loss)
        af = check_assignment(anchor_rows,zones,prev,M,anchor)
        require(set(default) == set(anchor) and af[1] == df[1]
                and sorted(set(anchor)-set(prev)) == baseline_guard["anchor_admissions"]
                and baseline_guard["anchor_audit"] == detail and af[4] <= sf[4] and af[5] <= sf[5]
                and (af[4],af[5]) == (baseline_guard["anchor_D"],baseline_guard["anchor_R"]),
                "Same-state clinical admission anchor differs")
        lost = sf[1]-f[1]
        n = roster_audit._score_guard(by_id, prev, strict, chosen, low, loss, lost, counts)
        require(guard["raw_loss_score"] == lost//100 == h["actual_score_loss"]
                and guard["anchor_score_loss"] == h["default_score_loss"] == (sf[1]-df[1])//100 and guard["n_low_ref"] == n
                and (guard["total_low_admitted"],guard["total_score_loss"]) == (low+n,loss+lost//100)
                and loss+lost//100 <= guard["cumulative_loss_limit"] == (low+n)//4,
                "Ordinary admission score ledger differs")
        path = baseline_guard["candidate_path"]
        if default == anchor:
            require(path == "bounded_ordinary_score", "Original clinical anchor path differs")
        elif path == "anchor_fixed_roster_flow":
            require((df[4],df[5]) == (af[4],af[5]), "Clinical anchor flow changed its optimal face")
        else:
            require(path in ("strict_fixed_roster","strict_fixed_roster_flow") and h["default_score_loss"] == 0
                    and dict(R=df[5],D=df[4],regret=baseline_guard["regret"]) in points,
                    "Original clinical action changed its strict frontier")
        horizon = min(clinical_cfg.horizon, 59-tick)
        roster_audit._guard(stats, clinical_cfg, default != anchor, horizon)
        require(stats["changed_vs_strict"] == (default != strict)
                and stats["budget_changed"] == (baseline_guard["regret"] != baseline_guard["ref_regret"]),
                "Baseline decision statistics differ")
        replay = (scenario["seed"] == first_seed and tick in roster_audit.REPLAY_TICKS) or (h["accepted"] and not replayed_accepted)
        if replay:
            baseline_step["solver_stats"] = {key:value for key,value in stats.items()
                                             if not key.startswith("churn_") and key != "total_seconds"}
            los_audit._replay(scenario,design,clinical_cfg,model,wait_model,rows,prev,admitted,arrivals,
                              (occupied,regret,low,loss),baseline_step,counts)
            replayed_accepted |= h["accepted"]

        # The queue-specific ledger is charged on patient-periods relative to
        # the true same-state minimum mismatch, with no borrowed future credit.
        queue = max(0,len(rows)-len(zones))
        queued = bool(queue)
        n_beds = len(default)
        queue_occupied += n_beds if queued else 0
        limit = cfg.queue_budget_bp*queue_occupied//10000
        global_credit = (occupied+n_beds)//100-regret
        gross_credit = max(0,min(limit-queue_regret,global_credit)) if queued else 0
        credit = min(gross_credit,cfg.instant_cap)
        eligible = queued and queue*10000 >= cfg.min_queue_bp*len(zones)
        risk_eligible = cfg.same_face_all and df[4]>0 and (df[5]>0 or bool(default.keys()-prev.keys()))
        dstar = baseline_guard["minimum_mismatch"]
        upper = max(df[4],min(baseline_guard["locked_mismatch"],dstar+credit,df[4]+cfg.instant_cap)) if eligible else df[4]
        if (cfg.same_face and not credit) or cfg.admission_epsilon is not None or cfg.same_face_all:
            upper = df[4]
        expected = dict(queue=queue,eligible=eligible,queue_occupied=queue_occupied,queue_regret_before=queue_regret,
                        queue_limit=limit,global_credit=global_credit,queue_allowance=credit,upper=upper,
                        gross_credit=gross_credit,risk_eligible=risk_eligible,window_before=window_until,
                        default_R=df[5],default_D=df[4],default_regret=max(0,df[4]-dstar))
        require(all(h[k] == v for k,v in expected.items()), "Queue ledger or cap is inconsistent")
        ordinary_choice = bool(detail["n_low_ref"] and any(p not in default and max(by_id[p]["initial_score"], by_id[p]["score"]) < HIGH for p in by_id))
        continuing = cfg.window and tick<=window_until
        cooldown = cfg.window and window_until>=0 and tick==window_until+1
        window_possible = not cfg.window or continuing or (not cooldown and gross_credit>=3 and tick<=56)
        considered = bool((eligible or risk_eligible) and window_possible and (df[5]>0 or risk_eligible) and
                          (upper>df[4] or cfg.same_face or cfg.same_face_all or (cfg.admission_epsilon is not None and ordinary_choice)))
        require(h["considered"] == considered and (h["alternate"] is not None) == considered
                and (h["default_assignment"] is not None) == considered, "Rematch candidate gating differs")
        accepted = proposed = False
        release_checked = False
        planning_checked = False
        reason = "ineligible"
        if considered:
            alternate = h["alternate"]
            other = alternate["assignment"]
            other_f = check_assignment(rows,zones,prev,M,other)
            require((cfg.admission_epsilon is not None or (set(other) == set(default) and other_f[1] == df[1])) and other_f[4] <= upper
                    and other_f[5] <= df[5] and (alternate["D"],alternate["R"]) == (other_f[4],other_f[5]),
                    "Fixed-roster alternate violates capacity, priority, or movement bounds")
            high = {p for p,r in by_id.items() if max(r["score"],r["initial_score"]) >= HIGH}
            require(set(other) & high == set(default) & high,"Alternate severe roster differs")
            if cfg.admission_epsilon is not None:
                roster_audit._score_guard(by_id,prev,strict,other,low,loss,sf[1]-other_f[1],Counter())
                default_cost = sum(r["waiting_cost"] for r in anchor_rows if r["pid"] in set(default)-set(prev))
                other_cost = sum(r["waiting_cost"] for r in anchor_rows if r["pid"] in set(other)-set(prev))
                require(other_cost <= default_cost + cfg.admission_epsilon and other_f[4] <= df[4],
                        "Near-roster alternative exceeded admission cost or mismatch tolerance")
                require(alternate["status"] == "OPTIMAL" and alternate["waiting_cost"] == other_cost
                        and alternate["loss"] == (sf[1]-other_f[1])//100,
                        "Near-roster objective or solver certification differs")
            require(all(zones[other[p]] == by_id[p]["zone"] for p in default
                        if max(by_id[p]["score"],by_id[p]["initial_score"]) >= HIGH and zones[default[p]] == by_id[p]["zone"]),
                    "Alternate loses a severe patient's matched preferred ward")
            require(all(other[p] == bed for p,bed in prev.items() if zones[bed] == by_id[p]["zone"]),
                    "Alternate moves an already matched incumbent")
            risk_pressure=_dynamic_pressure(rows,scenario,prev,default,admitted,tick,arrivals,model,design,pressure) if cfg.dynamic_risk else pressure
            require(h["risk_pressure"]==risk_pressure,"Local pressure vector differs from visible-state forecast")
            counts["dynamic_pressure_checks"]+=int(cfg.dynamic_risk)
            risk_default = _alternate_exposure(rows,scenario,prev,default,admitted,tick,moves,risk_pressure)
            risk_other = _alternate_exposure(rows,scenario,prev,other,admitted,tick,moves,risk_pressure)
            require(h["default_exposure"] == risk_default and alternate["exposure"] == risk_other,
                    "Alternate exposure objective differs")
            if cfg.admission_epsilon is None:
                require(alternate["solver"] in ("fixed","flow_rd","flow_dr","bounded","exact_face"),"Invalid exact fixed-roster solver path")
                require(cfg.same_face_all or alternate["solver"]!="exact_face","Unexpected exact-face solver")
                if cfg.same_face_all:
                    require((other_f[5],other_f[4])==(df[5],df[4]),"Risk-face alternate left the exact physical cost face")
            saved = df[5]-other_f[5]
            extra = max(0,other_f[4]-df[4])
            same_cost_improved=other_f[4]==df[4] and other_f[5]==df[5] and risk_other<risk_default
            proposed = same_cost_improved if cfg.same_face_all else saved>0 or (cfg.same_face and same_cost_improved)
            valid=proposed
            reason="direct" if proposed else "no_saving"
            if valid and cfg.release_horizon:
                release_checked=True
                spared=[p for p,b in prev.items() if default[p]!=b and other[p]==b]
                probabilities={}
                for patient in spared:
                    age=tick-admitted[patient]
                    cdf=by_id[patient]["clinical_cdf"]
                    probabilities[patient]=_release_probability(scenario["los_knots"],cdf,age,cfg.release_horizon)
                require(h["release_probabilities"]==probabilities,"Conditional release probabilities differ")
                valid=bool(probabilities) and min(probabilities.values())>=cfg.release_min
                counts["release_guards"]+=1
                counts["release_rejections"]+=int(not valid)
                if not valid:
                    reason="release_rejected"
            accepted=valid
            if cfg.confirm and valid and not continuing:
                if horizon:
                    planning_checked=True
                    a,b = h["expected_default"],h["expected_alternate"]
                    require(a is not None and b is not None, "Missing planning worlds")
                    seed = (scenario["seed"]*1000003+tick*9176+479+73856093)%2**32
                    rebuilt = _sample_values(rows,scenario,prev,admitted,tick,arrivals,default,other,baseline_guard,
                                             design,model,wait_model,clinical_cfg,regret,low,loss,clinical_cfg.samples,seed,
                                             cfg,queue_occupied,queue_regret)
                    require(rebuilt == [a,b], "Planning sample guards do not reproduce")
                    accepted = _better(b,a,2.5 if cfg.window else extra) and (not cfg.window or b["mismatch"]<=a["mismatch"]+2.5+1e-8)
                    reason = "confirmed" if accepted else "planning_rejected"
                    counts["planning_guards"] += 1
                    counts["window_planning_guards"]+=int(cfg.window)
                    if accepted:
                        a,b = h["confirmation_default"],h["confirmation_alternate"]
                        require(a is not None and b is not None, "Missing independent confirmation worlds")
                        rebuilt = _sample_values(rows,scenario,prev,admitted,tick,arrivals,default,other,baseline_guard,
                                                 design,model,wait_model,clinical_cfg,regret,low,loss,
                                                 clinical_cfg.validation_samples,(seed+1357913579)%2**32,cfg,queue_occupied,queue_regret)
                        require(rebuilt == [a,b], "Independent sample guards do not reproduce")
                        accepted = _better(b,a,2.5 if cfg.window else extra) and (not cfg.window or b["mismatch"]<=a["mismatch"]+2.5+1e-8)
                        if not accepted:
                            reason = "validation_rejected"
                        counts["validation_guards"] += 1
                        counts["window_validation_guards"]+=int(cfg.window)
                else:
                    accepted = saved > 0
                    reason = "terminal" if accepted else "no_future"
            if accepted and cfg.window:
                if continuing:
                    reason="window_continued"
                    counts["window_continuations"]+=1
                else:
                    window_until=tick+2
                    counts["window_starts"]+=1
            require(chosen == (other if accepted else default), "Incorrect rejection fallback or accepted alternate")
            counts["considered_alternates"] += 1
            counts["severe_ward_checks"] += 1
            counts["matched_incumbent_checks"] += 1
        if cfg.window and not accepted:
            window_until=-1
        require(h["window_after"]==window_until,"Window persistence, cooldown or early stop differs")
        require((h["risk_pressure"] is not None)==considered,"Unexpected risk pressure vector")
        require((h["release_probabilities"] is not None)==release_checked,"Unexpected release-probability gate")
        require(h["proposed"] == proposed and h["accepted"] == accepted and h["reason"] == reason
                and (accepted or chosen == default), "Churn proposal or acceptance differs")
        require((h["confirmation_default"] is not None) == (reason in ("confirmed","validation_rejected"))
                and (h["confirmation_alternate"] is not None) == (reason in ("confirmed","validation_rejected")),
                "Unexpected confirmation sample")
        require((h["expected_default"] is not None) == planning_checked
                and (h["expected_alternate"] is not None) == planning_checked,
                "Unexpected planning sample")
        delta = max(0,f[4]-dstar)
        queue_regret += delta if queued else 0
        occupied += n_beds
        regret += delta
        low += n
        loss += lost//100
        require(queue_regret == h["queue_regret_after"] <= limit and regret == guard["cumulative_regret"] <= occupied//100
                and guard["regret"] == delta and guard["cumulative_occupied"] == occupied
                and guard["credit"] == occupied-100*regret and f[4] <= upper
                and (not queued or delta <= credit) and (queued or f[4] == df[4]),
                "Actual global/queued mismatch ledger exceeded")
        actual_exposure = sum(max(1,by_id[p]["remaining_est_steps"])*(100+pressure[zones[b]])
                              for p,b in chosen.items() if by_id[p]["zone"] != zones[b])
        accepted_path = "near_roster" if cfg.admission_epsilon is not None else "risk_face" if cfg.same_face_all else "deferred_rematch"
        require(guard["forecast_cost"] == actual_exposure
                and guard["candidate_path"] == (accepted_path if accepted else path), "Actual guard path or exposure differs")
        require((h["actual_R"],h["actual_D"],h["saved_moves"],h["added_mismatch"]) == (f[5],f[4],df[5]-f[5],f[4]-df[4])
                and all(stats["churn_"+key] == h[key] for key in ("considered","proposed","accepted","saved_moves"))
                and h["roster_changed"] == (set(chosen) != set(default)) and h["saved_moves"] >= 0,
                "Actual transfer savings or trace flags differ")
        counts["decisions"] += 1
        counts["fixed_roster_checks"] += int(cfg.admission_epsilon is None)
        counts["near_roster_changes"] += int(h["roster_changed"])
        counts["anchor_cost_checks"] += 1
        counts["queued_ledger_checks"] += 1
        counts["accepted_alternates"] += int(accepted)
        if accepted and cfg.same_face_all:
            require(f[4]==df[4] and f[5]==df[5] and risk_other<risk_default,"Risk-face action changed exact RD or failed exposure improvement")
            counts["risk_face_changes"]+=1
        counts["same_state_saved_moves"] += h["saved_moves"]
        counts["extra_queued_mismatch_periods"] += delta if queued else 0
    require((low,loss) == (run["metrics"]["low_admissions"],run["metrics"]["priority_loss_score"]),
            "Final ordinary score ledger differs")
    metrics = run["metrics"]
    hs = [step["guard"]["churn"] for step in run["trace"]]
    required_metrics = dict(queue_regret=queue_regret,queue_occupied=queue_occupied,
                            churn_considered_steps=sum(h["considered"] for h in hs),
                            churn_accepted_steps=sum(h["accepted"] for h in hs),
                            churn_saved_moves=sum(h["saved_moves"] for h in hs),
                            churn_roster_changes=sum(h["roster_changed"] for h in hs))
    require(all(metrics[k] == v for k,v in required_metrics.items()), "Final churn metrics differ")
    counts["trajectories"] += 1


def independent_selection(result, scenarios, runner):
    """Recompute all point safety gates and the frozen selection hierarchy."""
    runs = result["runs"]
    scopes = {"overall":runs,
              "heavy":[r for r in runs if scenarios[r["scenario"]]["level"] in ("high","surge")],
              "surge":[r for r in runs if scenarios[r["scenario"]]["level"] == "surge"]}
    tables = {scope:los_audit._summarize(rs,result["summary"]) for scope,rs in scopes.items()}
    seeds = sorted({s["seed"] for s in scenarios.values()})
    require(len(seeds) == 12, "Development seed clusters differ")
    halves = [los_audit._summarize([r for r in scopes["surge"] if scenarios[r["scenario"]]["seed"] in half],result["summary"])
              for half in (seeds[:6],seeds[6:])]
    su = tables["surge"]
    wait, moves = los_audit.WAIT, los_audit.MOVE
    candidates = {}
    for name in runner.RULES:
        checks = {ref:{scope:los_audit._quality(table[name], table[ref]) for scope,table in tables.items()}
                  for ref in runner.CONTROLS}
        safe = all(all(check.values()) for per_scope in checks.values() for check in per_scope.values())
        m = 1-su[name][moves]/su[runner.CLINICAL][moves]
        w = 1-su[name][wait]/su[runner.PRIOR][wait]
        half = [1-table[name][moves]/table[runner.CLINICAL][moves] for table in halves]
        candidates[name] = dict(safe=safe,checks=checks,move_reduction=m,wait_vs_prior=w,
                                wait_difference_clinical=su[name][wait]-su[runner.CLINICAL][wait],half_moves=half,
                                qualified=safe and m>=runner.MOVE_TARGET and w>=runner.RETAIN_WAIT and min(half)>=0,
                                directional=safe and m>0 and w>=runner.RETAIN_WAIT)
    ordered = sorted(runner.RULES,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],
                      candidates[n]["move_reduction"],candidates[n]["wait_vs_prior"],n),reverse=True)
    safe = [n for n in ordered if candidates[n]["safe"]]
    chosen = (safe or ordered)[0]
    budget = next((n for n in safe if runner.RULES[n].queue_budget_bp > 0),None)
    zero = next((n for n in safe if runner.RULES[n].queue_budget_bp == 0),None)
    return dict(chosen=chosen,best_budgeted=budget,best_zero=zero,qualified=candidates[chosen]["qualified"],
                candidates=candidates,tables=tables)


def independent_pairs(result, scenarios, chosen, runner):
    """Regenerate paired seed-cluster bootstrap estimates for both primary metrics."""
    lookup={(r["scenario"],r["method"]):r["metrics"] for r in result["runs"]}
    output = {}
    for scope, condition in (("overall",lambda s:True),("heavy",lambda s:s["level"] in ("high","surge")),
                             ("surge",lambda s:s["level"]=="surge")):
        subset = {sid:s for sid,s in scenarios.items() if condition(s)}
        groups = [[sid for sid,s in subset.items() if s["seed"]==seed] for seed in sorted({s["seed"] for s in subset.values()})]
        draw = np.random.default_rng(20261222).integers(0,len(groups),size=(50000,len(groups)))
        comparisons = {}
        for control in runner.CONTROLS:
            if control == chosen:
                continue
            metrics = {}
            for metric in (los_audit.WAIT, los_audit.MOVE):
                pair = np.asarray([[mean(lookup[sid,name][metric] for sid in ids) for name in (chosen,control)] for ids in groups])
                diff = pair[:,0]-pair[:,1]
                effects = diff[draw].mean(axis=1)
                item = dict(candidate_mean=float(pair[:,0].mean()),reference_mean=float(pair[:,1].mean()),
                            difference=float(diff.mean()),lower_95=float(np.quantile(effects,.05)),upper_95=float(np.quantile(effects,.95)),
                            ci95=np.quantile(effects,[.025,.975]).tolist())
                if metric == los_audit.MOVE:
                    denom = pair[:,1][draw].mean(axis=1)
                    if pair[:,1].mean()>0 and np.all(denom>0):
                        item.update(ratio=float(pair[:,0].mean()/pair[:,1].mean()),
                                    ratio_upper_95=float(np.quantile(pair[:,0][draw].mean(axis=1)/denom,.95)))
                metrics[metric]=item
            comparisons[control]=metrics
        output[scope]=comparisons
    return output


def audit_stage(stage, design, bundle, plan):
    import run_churn_refinement as runner
    from multistage_forecast_v2 import load_training_forecast_v2

    start = perf_counter()
    is_development = stage == "development"
    require(stage in runner.SPECS and json.loads(json.dumps(plan)) == load(OUT/"protocol.json") and plan["design"] == design
            and plan["source_sha256"] == runner.source_hashes()
            and plan["rules"] == {n:asdict(c) for n,c in runner.RULES.items()}
            and plan["controls"] == list(runner.CONTROLS) and plan["margins"] == runner.first.MARGINS
            and plan["move_target"] == runner.MOVE_TARGET and plan["retain_wait_target"] == runner.RETAIN_WAIT,
            "Frozen churn protocol differs")
    require(plan["cohort_audit_sha256"] == digest(OUT/"cohort_audit.json")
            and plan["diagnosis_sha256"] == digest(OUT/"diagnosis.json")
            and plan["development_cohort_sha256"] == digest(DEVELOPMENT)
            and plan["sealed_test_sha256"] == load(OUT/"cohort_audit.json")["files"][TEST.stem]["sha256"],
            "Frozen cohort fingerprints differ")
    previous = runner.los.OUT
    require(plan["previous_protocol_sha256"] == digest(previous/"schedule_protocol.json")
            and plan["previous_selection_sha256"] == digest(previous/"final_selection.json")
            and plan["prediction_selection_sha256"] == digest(runner.los.PREDICTION)
            and plan["previous_validation_sha256"] == digest(previous/"confirmation_validation.json")
            and plan["previous_result_sha256"] == digest(previous/"confirmation.json"),
            "Previous authenticated evidence changed")
    prediction = load(runner.los.PREDICTION)
    require(bundle.selected == prediction["selected"] and digest(previous/"los_bundle.joblib") == prediction["bundle_sha256"],
            "Clinical prediction bundle differs")
    prior_validation = load(previous/"confirmation_validation.json")
    require(prior_validation["status"] == "passed" and prior_validation["result_sha256"] == plan["previous_result_sha256"]
            and load(previous/"final_selection.json")["chosen"] == runner.CLINICAL,"Previous clinical selection was not authenticated")
    choice = None if is_development else runner.gate()
    if not is_development:
        require(digest(TEST) == plan["sealed_test_sha256"],"Sealed ninth cohort changed")
    profiles = verify_cohort_manifest(stage,selection_validated=not is_development)
    beds,seeds,layout,levels=runner.SPECS[stage]
    spec=dict(beds=list(beds),seeds=list(seeds),layout=layout,loads=list(levels))
    require(spec == plan["stages"][stage],"Scenario grid changed")
    expected_hashes,lookup = los_audit._grid(profiles,design,bundle,spec)
    names = list(runner.methods_for(stage))
    expected_manifest = dict(protocol_sha256=digest(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                             selection_sha256=None if is_development else digest(OUT/"selection.json"),
                             methods=names,scenarios=expected_hashes,
                             archived_controls=plan["previous_result_sha256"] if is_development else None)
    path = OUT/f"{stage}.json"
    result = load(path)
    require(result["manifest"] == expected_manifest and result["methods"] == names and result["stage"] == stage,
            "Result manifest differs")
    scenarios=runner.first.restore(result)
    require(len(scenarios) == len(result["scenarios"]) == len(expected_hashes)
            and {r["id"]:r["sha256"] for r in result["scenarios"]} == expected_hashes, "Scenario hashes differ from reconstructed grid")
    for scenario in scenarios.values():
        ids={p["profile_id"] for p in scenario["patients"].values()}
        require(len(ids)==len(scenario["patients"]) and ids <= set(lookup),"Scenario includes repeated or unknown patient")
    pairs={(sid,name) for sid in scenarios for name in names}
    require(len(result["runs"]) == len(pairs) and {(r["scenario"],r["method"]) for r in result["runs"]} == pairs,"Unpaired runs")
    archived = {}
    if is_development:
        old=load(previous/"confirmation.json")
        require(all(old["manifest"]["scenarios"].get(sid)==sha for sid,sha in expected_hashes.items()),"Archived scene hash differs")
        archived={(r["scenario"],r["method"]):r for r in old["runs"] if r["scenario"] in scenarios and r["method"] in runner.CONTROLS}
        require(len(archived)==len(scenarios)*len(runner.CONTROLS),"Archived controls incomplete")
        del old
    model=load_training_forecast_v2()
    wait_model=load(roster_audit.FIFTH.parent/"protocol.json")["forecast"]
    counters={name:Counter() for name in names}
    first_seed=min(s["seed"] for s in scenarios.values())
    for index,run in enumerate(result["runs"],1):
        name,sid=run["method"],run["scenario"]
        scenario=scenarios[sid]
        try:
            if is_development and name in runner.CONTROLS:
                require(run==archived[sid,name],"Archived trajectory differs")
                roster_audit.check_metrics(scenario,run)
                counters[name]["trajectories"]+=1
                counters[name]["decisions"]+=len(run["trace"])
                counters[name]["archived_controls_recomputed"]+=1
            elif name == runner.BASE:
                roster_audit.audit_control(scenario,run,design,model._legacy,wait_model,first_seed,counters[name])
            elif name == runner.PRIOR:
                roster_audit.audit_roster(scenario,run,design,runner.los.prior.RULES[name],model,wait_model,first_seed,counters[name])
            elif name == runner.CLINICAL:
                los_audit._audit(scenario, run, design,runner.los.RULES[name],model,wait_model,first_seed,counters[name],lookup)
            else:
                audit_churn(scenario,run,design,runner.RULES[name],model,wait_model,counters[name],first_seed)
        except Exception as exc:
            raise AssertionError(f"{stage} / {sid} / {name}: {exc}") from exc
        if index%96==0:
            print("Verified",stage,index,"/",len(result["runs"]),flush=True)
    require(los_audit._summarize(result["runs"],result["summary"]) == result["summary"],"Independent trajectory summaries differ")
    total=sum(counters.values(),Counter())
    require(total["trajectories"] == len(pairs) and total["decisions"] == sum(s["horizon"] for s in scenarios.values())*len(names),
            "Incomplete verification")
    report=dict(status="passed",stage=stage,scenarios=len(scenarios),profiles_available=len(profiles),by_method=counters,**total,
                protocol_sha256=expected_manifest["protocol_sha256"],selection_sha256=expected_manifest["selection_sha256"],
                verifier_sha256=digest(Path(__file__)),result_sha256=digest(path),cohort_audit_sha256=digest(OUT/"cohort_audit.json"))
    if is_development:
        choice=independent_selection(result,scenarios,runner)
        report["selection_recomputed"]=choice
    report["primary_pairs_recomputed"]=independent_pairs(result,scenarios,choice["chosen"],runner)
    report["audit_seconds"]=perf_counter()-start
    print("Verified",stage,len(scenarios),"scenarios",dict(total),flush=True)
    return result,scenarios,report
