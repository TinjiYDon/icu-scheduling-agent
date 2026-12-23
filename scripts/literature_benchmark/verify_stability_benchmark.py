"""Independent exact-model microchecks, trajectory audit and paired statistics."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
from itertools import permutations
from math import ceil, isclose, isfinite
import json
from pathlib import Path
import random
from statistics import mean
import zipfile

import numpy as np

from evaluation import evaluate_trace, scenario_digest, score_at, state_rows
from research_model import evaluate, _solve
from run_stability_benchmark import (OUT, COHORT, CONFIGS, HIGH, MARGINS, METRICS,
                                     prepare, make_scenario, pressure_for, select, summarize,
                                     group, save, load, LOADS, DEV_SEEDS, TEST_SEEDS, ROBUST_SEEDS, BASELINES,
                                     V_METHODS, V_COSTS, select_comparator)
from stability_model import GuardConfig, GuardedPolicy, priority_cutoff, locked_min_mismatch
from verify_experiment import direct_totals


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def close(a,b):
    if a is None or b is None:
        require(a == b, "Undefined metric disagreement")
    else:
        require(isclose(a,b,rel_tol=1e-9,abs_tol=1e-9), f"Metric disagreement {a} vs {b}")


def check_clinical_source():
    cohort = load(COHORT)
    metadata, profiles = cohort["metadata"], cohort["profiles"]
    require(len(profiles)==metadata["counts"]["complete_unique_subjects"]==len({p["profile_id"] for p in profiles}),"Clinical patient count mismatch")
    require(all(set(p)=={"profile_id","zone","scores","residual_hours"} and len(p["scores"])==7
                and all(type(v) is int and 0<=v<=12 for v in p["scores"])
                and isfinite(p["residual_hours"]) and p["residual_hours"]>0 for p in profiles),"Malformed or identifying cohort row")
    root = OUT.parents[1]
    with zipfile.ZipFile(root/"mimic-iv-3.1.zip") as archive:
        for src in metadata["source_members"].values():
            info = archive.getinfo(src["member"])
            require(info.CRC==src["zip_crc32"] and info.file_size==src["zipped_member_uncompressed_bytes"],"Clinical archive member fingerprint mismatch")
    for key,path in (("archive_file_sha256",root/"icu-scheduling-archive-work/artifacts/sofa_sample/sofa_sample.json"),
                     ("ward_audit_file_sha256",root/"output/icu_case_30_20_20261112/ward_cohort_audit.json")):
        require(hashlib.sha256(path.read_bytes()).hexdigest()==metadata["exclusions"][key],"Clinical exclusion source changed")
    require(all(metadata["validation"].values()) and metadata["counts"]["profile_subject_overlap_with_excluded"]==0,"Clinical extraction checks failed")
    return dict(profiles=len(profiles),snapshots=7*len(profiles),archive_member_crc_validated=True,exclusion_hashes_validated=True)


def brute_force_cases():
    """Enumerate physical assignments, including zone permutations and priority ties."""
    randomizer = random.Random(20261220)
    cases = 0
    for index in range(160):
        B = randomizer.randint(1,4)
        labels = ["A","B","C"][:min(B,3)]
        zones = {b+1:labels[b%len(labels)] for b in range(B)}
        N = randomizer.randint(0, min(6,B+2))
        rows = []
        for p in range(N):
            score = randomizer.randint(0,3)
            rows.append(dict(pid=f"p{p}",rank=p,score=score,W=1000+100*score,
                             zone=randomizer.choice(labels),remaining_est_steps=randomizer.randint(1,20)))
        old_count = randomizer.randint(0,min(B,N))
        old_ids = randomizer.sample([r["pid"] for r in rows],old_count)
        previous = dict(zip(old_ids,randomizer.sample(list(zones),old_count)))
        M = randomizer.randint(0,min(2,B))
        pressure = {g:randomizer.randint(0,200) for g in labels}
        occup = min(N,B)
        feasible = []
        for pids in permutations([r["pid"] for r in rows],occup):
            if not set(previous)<=set(pids):
                continue
            for beds in permutations(zones,occup):
                assignment = dict(zip(pids,beds))
                f = evaluate(rows,zones,assignment,previous)
                if f[5]<=M:
                    exposure = sum(r["remaining_est_steps"]*(100+pressure[zones[assignment[r["pid"]]]])
                                   for r in rows if r["pid"] in assignment and zones[assignment[r["pid"]]]!=r["zone"])
                    feasible.append((f,exposure))
        best = max(f[1] for f,_ in feasible)
        strict = [(f,e) for f,e in feasible if f[1]==best]
        dstar = min(f[4] for f,_ in strict)
        d0 = min(f[4] for f,_ in strict if f[5]==0)
        configs = (GuardConfig(),GuardConfig(static_allowance=1),GuardConfig(regret_bp=2500),
                   GuardConfig(regret_bp=2500,forecast_tie=False))
        for config in configs:
            policy = GuardedPolicy(config,pressure)
            # Seed a valid budget history to exercise carried credit, including
            # credit that was spent by prior decisions.
            policy.total_occupied = 12
            policy.total_regret = 1 if config.regret_bp else 0
            answer = policy(rows,zones,previous,M)
            f = evaluate(rows,zones,answer,previous)
            audit = policy.last_audit
            upper = min(d0,dstar+(config.static_allowance if config.static_allowance is not None else
                                  min((config.regret_bp*(12+occup))//10000-(1 if config.regret_bp else 0),
                                      ceil(config.instant_cap_bp*occup/10000))))
            expected = min((v[5],v[4],e if config.forecast_tie else 0) for v,e in strict if v[4]<=upper)
            require((f[5],f[4],audit["forecast_cost"])==expected,"Guard solver differs from physical enumeration")
            require(audit["minimum_mismatch"]==dstar and audit["locked_mismatch"]==d0 and audit["priority_optimum"]==best,
                    "Analytic or CP-SAT reference differs from physical enumeration")
            require(audit["mismatch_upper"]==upper,"Matching budget upper differs")
            cases += 1
    return cases


def audit_stage(stage, pool, design):
    result = load(OUT/f"{stage}.json")
    scenarios = {}
    for record in result["scenarios"]:
        s = record["scenario"]
        s["zones"] = {int(b):g for b,g in s["zones"].items()}
        regenerated = make_scenario(pool,design,seed=s["seed"],beds=len(s["zones"]),level=s["level"],layout=s["layout"])
        require(scenario_digest(s)==record["sha256"]==scenario_digest(regenerated),"Scenario content differs from deterministic regeneration")
        require(len({p["profile_id"] for p in s["patients"].values()})==len(s["patients"]),"Repeated clinical subject within scenario")
        scenarios[record["id"]] = s
    chosen = load(OUT/"selection.json")["chosen"]
    v_chosen = load(OUT/"comparator_selection.json")["chosen"]
    counterpart = chosen.removesuffix("_no_forecast") if not CONFIGS[chosen].forecast_tie else chosen+"_ablation"
    if stage=="calibration":
        expected_seeds,expected_beds,layout,methods = DEV_SEEDS,[40],"equal",{"current",*CONFIGS}
    elif stage=="comparator_calibration":
        expected_seeds,expected_beds,layout,methods = DEV_SEEDS,[40],"equal",set(V_METHODS)
    elif stage=="held_out":
        expected_seeds,expected_beds,layout,methods = TEST_SEEDS,[40,80],"equal",{*BASELINES,v_chosen,chosen,"lookahead_exact","budget_005",counterpart}
    else:
        expected_seeds,expected_beds,layout,methods = ROBUST_SEEDS,[80],"proportional",{*BASELINES,v_chosen,chosen,"lookahead_exact","budget_005",counterpart}
    require(set(scenarios)=={f"{layout}-{beds}-{level}-{seed}" for beds in expected_beds for level in LOADS for seed in expected_seeds},"Frozen scenario grid differs")
    require(set(result["methods"])==methods,"Frozen method set differs")
    keys = [(r["scenario"],r["method"]) for r in result["runs"]]
    require(set(keys)=={(sid,name) for sid in scenarios for name in result["methods"]} and len(keys)==len(set(keys)),"Unpaired or duplicate trajectories")
    counts = Counter()
    for r in result["runs"]:
        s = scenarios[r["scenario"]]
        metrics = r["metrics"]
        trace = r["trace"]
        computed = evaluate_trace(s,trace,s["move_budget"],HIGH)
        for name,value in computed.items():
            if isinstance(value,(int,float)) or value is None:
                close(value,metrics[name])
        direct_totals(s,trace,metrics,HIGH)
        previous = dict(s["initial"])
        admitted = {p:0 for p in previous}
        actual_moves = Counter()
        high_moves = loss_steps = budget_sum = regret_sum = 0
        config_name = r["method"].removesuffix("_ablation")
        config = CONFIGS.get(config_name)
        if config is not None and r["method"].endswith("_ablation"):
            config = GuardConfig(regret_bp=config.regret_bp,static_allowance=config.static_allowance,
                                 instant_cap_bp=config.instant_cap_bp,forecast_tie=False)
        for step in trace:
            t = step["t"]
            previous = {p:b for p,b in previous.items() if p not in step["departures"]}
            rows = state_rows(s,t,previous,admitted)
            # Independently compute the first k priority sum directly, without
            # using the cutoff helper. Admission ties may differ across methods.
            available = len(s["zones"])-len(previous)
            waiting = sorted((x["W"] for x in rows if x["pid"] not in previous),reverse=True)
            raw_best = sum(x["W"] for x in rows if x["pid"] in previous)+sum(waiting[:available])
            loss = raw_best-step["f"][1]
            require(loss==step["priority_loss"] and loss>=0,"Incorrect priority loss")
            loss_steps += int(loss>0)
            changes = [p for p in previous if step["assignment"][p]!=previous[p]]
            actual_moves.update(changes)
            high_moves += sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
            if config is not None:
                require(step["fallback"] is None and step["guard"] is not None and loss==0,"Guard failure")
                a = step["guard"]
                k, req, elig, _ = priority_cutoff(rows,s["zones"],previous)
                d0 = locked_min_mismatch(rows,s["zones"],previous,k,req,elig)
                n = step["f"][0]
                budget_sum += n
                limit = config.regret_bp*budget_sum//10000
                allowance = config.static_allowance if config.static_allowance is not None else min(limit-regret_sum,ceil(config.instant_cap_bp*n/10000))
                dstar = a["minimum_mismatch"]
                regret = step["f"][4]-dstar
                regret_sum += regret
                require(a["priority_optimum"]==raw_best and a["locked_mismatch"]==d0 and 0<=dstar<=d0,
                        "Invalid saved local baseline")
                caps = Counter(s["zones"].values())
                mandatory = Counter(row["zone"] for row in rows if row["pid"] in previous or row["pid"] in req)
                ties = Counter(row["zone"] for row in rows if row["pid"] in elig-req)
                unlimited_matches = sum(min(caps[g],mandatory[g]) for g in caps)+min(k-len(req),sum(min(ties[g],max(0,caps[g]-mandatory[g])) for g in caps))
                lower = max(0,n-unlimited_matches,d0-2*s["move_budget"])
                require(dstar>=lower,"Reference mismatch violates independent lower bound")
                # Independent existing full-row CP-SAT lex rule proves dstar on
                # a fixed sample, including states not tight at the analytic bound.
                if counts["guarded_decisions"] % 211 == 0 or (dstar>lower and counts["guarded_decisions"] % 43 == 0):
                    reference = _solve(rows,s["zones"],previous,s["move_budget"])
                    require(reference["status"]=="OPTIMAL" and reference["f"][1]==raw_best and reference["f"][4]==dstar,
                            "Saved minimum mismatch differs from independent exact reference")
                    require(step["f"][5]<=reference["f"][5] and (regret==0 or step["f"][5]<reference["f"][5]),
                            "Guard spends mismatch regret without reducing local optimal moves")
                    counts["independent_reference_states"] += 1
                    counts["reference_states_with_fewer_moves"] += int(step["f"][5]<reference["f"][5])
                expected_cost = 0
                if config.forecast_tie:
                    pressure = pressure_for(s,design)
                    for p,b in step["assignment"].items():
                        g = s["zones"][b]
                        if g!=s["patients"][p]["zone"]:
                            spent = t-admitted[p] if p in previous else 0
                            expected_cost += design["forecast"][group(s["patients"][p]["scores"][0])][spent]*(100+pressure[g])
                require(a["forecast_cost"]==expected_cost,"Independent forecast cost differs")
                upper = min(d0,dstar+allowance)
                require(a["mismatch_upper"]==upper and a["allowance"]==allowance and 0<=regret and step["f"][4]<=upper,
                        "Invalid local match guard")
                require((a["regret"],a["cumulative_regret"],a["cumulative_occupied"],a["cumulative_limit"])==(regret,regret_sum,budget_sum,limit),"Budget accounting differs")
                if config.static_allowance is None:
                    require(regret_sum<=limit,"Cumulative regret exceeds budget")
                counts["guarded_decisions"] += 1
            for p in step["new"]:
                admitted[p] = t
            previous = step["assignment"]
        require(metrics["repeat_moves"]==sum(max(0,v-1) for v in actual_moves.values()) and metrics["high_score_moves"]==high_moves and metrics["priority_loss_steps"]==loss_steps,
                "Additional stability metrics differ")
        counts["decisions"] += len(trace)
        counts["fallbacks"] += metrics["fallback_count"]
        if r["method"]=="current":
            require(metrics["fallback_count"]==0 and metrics["priority_loss_steps"]==0,"Current comparator was not exact")
    for name,ms in summarize(result["runs"]).items():
        for metric,value in ms.items():
            close(value,result["summary"][name][metric])
    return result, scenarios, dict(scenarios=len(scenarios),trajectories=len(keys),**counts)


def paired_stats(result, scenarios, chosen):
    """Paired bootstrap resamples seed blocks across bed counts/load tiers."""
    lookup = {(r["scenario"],r["method"]):r["metrics"] for r in result["runs"]}
    seeds = sorted({s["seed"] for s in scenarios.values()})
    generator = np.random.default_rng(20261220)
    draw = generator.integers(0,len(seeds),size=(10000,len(seeds)))
    metrics = ("matching_rate","admission_rate","high_mean_wait_h","weighted_wait_h_per_applicant",
               "moves_per_100_patient_days","moves","repeat_moves","high_score_moves")
    def compare(method,reference):
        stats = {}
        for metric in metrics:
            a = np.array([mean(lookup[sid,method][metric] for sid,s in scenarios.items() if s["seed"]==seed) for seed in seeds])
            b = np.array([mean(lookup[sid,reference][metric] for sid,s in scenarios.items() if s["seed"]==seed) for seed in seeds])
            diff = a-b
            boot = diff[draw].mean(axis=1)
            stats[metric] = dict(difference=float(diff.mean()),lower_95=float(np.quantile(boot,.05)),upper_95=float(np.quantile(boot,.95)),
                                 ci95=[float(v) for v in np.quantile(boot,[.025,.975])],
                                 seed_differences={str(seed):float(value) for seed,value in zip(seeds,diff)},
                                 leave_one_seed_out=[float(np.mean(np.delete(diff,i))) for i in range(len(diff))])
            if metric=="moves_per_100_patient_days" and b.mean()>0 and np.all(b[draw].mean(axis=1)>0):
                ratio = a[draw].mean(axis=1)/b[draw].mean(axis=1)
                stats[metric].update(ratio=float(a.mean()/b.mean()),ratio_upper_95=float(np.quantile(ratio,.95)))
        return stats
    all_stats = {method:compare(method,"current") for method in result["methods"] if method!="current"}
    def assess(method):
        s = all_stats[method]
        point = result["summary"][method]
        move = s["moves_per_100_patient_days"]
        return {
            "matching_noninferiority":s["matching_rate"]["lower_95"]>=MARGINS["matching_rate"],
            "admission_noninferiority":s["admission_rate"]["lower_95"]>=MARGINS["admission_rate"],
            "high_wait_noninferiority":s["high_mean_wait_h"]["upper_95"]<=MARGINS["high_mean_wait_h"],
            "weighted_wait_noninferiority":s["weighted_wait_h_per_applicant"]["upper_95"]<=MARGINS["weighted_wait_h_per_applicant"],
            "move_rate_reduction":move.get("ratio",float("inf"))<=1-MARGINS["move_reduction"] and move.get("ratio_upper_95",float("inf"))<1,
            "priority_and_feasibility":point["priority_loss_steps"]==0 and point["fallback_count"]==0,
        }
    acceptance = assess(chosen)
    sensitivity = {name:assess(name) for name in ("budget_005","lookahead_exact") if name!=chosen}
    literature = {name:compare(chosen,name) for name in result["methods"] if name in ("oreilly","wan_adapt") or name.startswith("vancroonenburg")}
    return dict(seed_clusters=len(seeds),bootstrap_draws=len(draw),comparisons_to_current=all_stats,
                comparisons_to_literature=literature,acceptance=acceptance,all_criteria_passed=all(acceptance.values()),
                secondary_acceptance=sensitivity)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--micro-only",action="store_true")
    args = parser.parse_args()
    mc = brute_force_cases()
    print(f"Passed {mc} guarded exact comparisons to physical assignment enumeration",flush=True)
    if args.micro_only:
        return
    dev,test,design = prepare()
    clinical_checks = check_clinical_source()
    require(set(design["dev_ids"]).isdisjoint(design["test_ids"]),"Development and test overlap")
    require(json.dumps(design,sort_keys=True)==json.dumps(load(OUT/"protocol.json"),sort_keys=True),"Frozen protocol differs from code and cohort")
    selection = load(OUT/"selection.json")
    comparator_selection = load(OUT/"comparator_selection.json")
    comparator_protocol = load(OUT/"comparator_protocol.json")
    require(tuple(comparator_protocol["cost_steps"])==V_COSTS and tuple(comparator_protocol["methods"])==V_METHODS,"Comparator tuning grid differs")
    frozen_plan = load(OUT/"test_plan.json")
    require(frozen_plan["primary"]==selection["chosen"] and frozen_plan["comparator"]==comparator_selection["chosen"],"Test plan differs from selections")
    checked = dict(status="passed",micro_exact_cases=mc,clinical_cohort_sha256=design["cohort_sha256"],
                   development_subjects=len(dev),test_subjects=len(test),stages={},selection=selection,comparator_selection=comparator_selection,
                   clinical_checks=clinical_checks,
                   source_code_sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in
                                       (Path(__file__).with_name(name) for name in ("stability_model.py","run_stability_benchmark.py","verify_stability_benchmark.py","prepare_stability_cohort.py","write_stability_report.py","evaluation.py","exact.py","oreilly.py","vancroonenburg.py","wan.py"))})
    statistics = {}
    calibration = None
    for stage,pool in (("calibration",dev),("comparator_calibration",dev),("held_out",test),("robustness",test)):
        if not (OUT/f"{stage}.json").exists():
            raise FileNotFoundError(stage)
        result,scenarios,counts = audit_stage(stage,pool,design)
        checked["stages"][stage] = counts
        print(stage,counts,flush=True)
        if stage=="calibration":
            require(selection==select(result),"Selection did not follow development rule")
            calibration = result
        elif stage=="comparator_calibration":
            require(comparator_selection==select_comparator(calibration,result),"Comparator selection did not follow development rule")
        else:
            require(set(result["methods"])==set(frozen_plan["methods"]),"Test method plan differs")
            statistics[stage] = paired_stats(result,scenarios,selection["chosen"])
    save(OUT/"validation.json",checked)
    save(OUT/"statistics.json",statistics)
    print("Held-out acceptance:",statistics["held_out"]["acceptance"],flush=True)


if __name__=="__main__":
    main()
