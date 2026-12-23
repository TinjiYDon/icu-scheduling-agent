"""Recompute the independent confirmation and paired statistics."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
from math import ceil, isfinite
from pathlib import Path
import random
from statistics import mean
import sys
import zipfile

import numpy as np
import ortools

from evaluation import evaluate_trace, scenario_digest, score_at, state_rows
from research_model import _solve
from run_pressure_confirmation import OUT, PRIOR, COHORT, PRIMARY, METHODS, SPECS, freeze, scenarios_for, sha
from run_stability_benchmark import CONFIGS, HIGH, LOADS, group, pressure_for, summarize, save, load
from stability_model import priority_cutoff, locked_min_mismatch
from verify_experiment import direct_totals
from verify_stability_benchmark import close, require, paired_stats


def clinical_check():
    fresh = load(COHORT)
    m,profiles = fresh["metadata"],fresh["profiles"]
    require(all(m["validation"].values()),"Clinical extraction validation failed")
    require(m["candidate_subject_offset"]==2500 and m["candidate_subject_limit"]==3000,"Clinical candidate frame changed")
    prior = m["prior_cohort"]
    require(prior["sha256"]==sha(PRIOR/"clinical_cohort.json") and prior["previous_profiles_reconstructed_exactly"],"Previous source reconstruction failed")
    for key in ("candidate_subject_overlap_count","complete_subject_overlap_count","confirmation_complete_overlap_with_previous_candidates","confirmation_candidate_overlap_with_original_exclusions"):
        require(prior[key]==0,"Raw subject overlap")
    require(len(profiles)==m["counts"]["complete_unique_subjects"]==len({p["profile_id"] for p in profiles}),"Cohort count differs")
    require(all(set(p)=={"profile_id","zone","scores","residual_hours"} and len(p["scores"])==7 and
                all(type(v) is int and 0<=v<=12 for v in p["scores"]) and
                isfinite(p["residual_hours"]) and p["residual_hours"]>0 for p in profiles),"Malformed clinical profile")
    workspace = OUT.parents[1]
    with zipfile.ZipFile(workspace/"mimic-iv-3.1.zip") as archive:
        for src in m["source_members"].values():
            item = archive.getinfo(src["member"])
            require(item.CRC==src["zip_crc32"] and item.file_size==src["zipped_member_uncompressed_bytes"],"Source member fingerprint differs")
    for key,path in (("archive_file_sha256",workspace/"icu-scheduling-archive-work/artifacts/sofa_sample/sofa_sample.json"),
                     ("ward_audit_file_sha256",workspace/"output/icu_case_30_20_20261112/ward_cohort_audit.json")):
        require(sha(path)==m["exclusions"][key],"Exclusion provenance differs")
    return dict(profiles=len(profiles),snapshots=7*len(profiles),candidate_ranks=[2501,5500],raw_subject_overlap=0,prior_cohort_reconstructed=True)


def audit(stage,pool,design):
    result = load(OUT/f"{stage}.json")
    require(result["protocol_sha256"]==sha(OUT/"protocol.json"),"Protocol fingerprint differs")
    expected = {r["id"]:r["sha256"] for r in scenarios_for(pool,design,stage)}
    scenarios = {}
    for record in result["scenarios"]:
        s = record["scenario"]
        s["zones"] = {int(b):g for b,g in s["zones"].items()}
        require(scenario_digest(s)==record["sha256"]==expected[record["id"]],"Scenario differs from frozen regenerated state")
        require(len({p["profile_id"] for p in s["patients"].values()})==len(s["patients"]),"Within-scenario reused patient")
        scenarios[record["id"]] = s
    require(set(scenarios)==set(expected) and tuple(result["methods"])==METHODS,"Incomplete scenario grid or method set")
    seen = set()
    counts = Counter()
    status = {name:Counter() for name in METHODS}
    for run in result["runs"]:
        sid,name = run["scenario"],run["method"]
        require((sid,name) not in seen,"Duplicate trajectory")
        seen.add((sid,name))
        s = scenarios[sid]
        metrics = run["metrics"]
        trace = run["trace"]
        computed = evaluate_trace(s,trace,s["move_budget"],HIGH)
        for metric,v in computed.items():
            if isinstance(v,(int,float)) or v is None:
                close(v,metrics[metric])
        direct_totals(s,trace,metrics,HIGH)
        previous = dict(s["initial"])
        admitted = {p:0 for p in previous}
        occupied = regret = high_moves = loss_steps = 0
        moved = Counter()
        pressure = pressure_for(s,design)
        guarded = name in CONFIGS or name in (PRIMARY,"pressure_90")
        config = CONFIGS.get(name,CONFIGS["budget_010"])
        for step in trace:
            t = step["t"]
            previous = {p:b for p,b in previous.items() if p not in step["departures"]}
            rows = state_rows(s,t,previous,admitted)
            waiting = sorted((r["W"] for r in rows if r["pid"] not in previous),reverse=True)
            k = min(len(waiting),len(s["zones"])-len(previous))
            raw = sum(r["W"] for r in rows if r["pid"] in previous)+sum(waiting[:k])
            loss = raw-step["f"][1]
            require(loss>=0 and loss==step["priority_loss"],"Wrong raw priority accounting")
            loss_steps += int(loss>0)
            changes = [p for p,b in previous.items() if step["assignment"][p]!=b]
            moved.update(changes)
            high_moves += sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
            if guarded:
                require(step["fallback"] is None and loss==0 and step["guard"] is not None,"Guard or priority failure")
                a = step["guard"]
                n = step["f"][0]
                occupied += n
                limit = config.regret_bp*occupied//10000
                protected = (len(rows)>len(s["zones"]) if name==PRIMARY else
                             10*n>=9*len(s["zones"]) if name=="pressure_90" else False)
                allowance = 0 if protected else min(limit-regret,ceil(config.instant_cap_bp*n/10000))
                if name in (PRIMARY,"pressure_90"):
                    require(a["pressure_protected"]==protected,"Pressure trigger differs")
                kk,req,elig,best = priority_cutoff(rows,s["zones"],previous)
                d0 = locked_min_mismatch(rows,s["zones"],previous,kk,req,elig)
                dstar = a["minimum_mismatch"]
                # Independent lower bound with no transfer restriction and
                # the maximum two potential mismatch corrections per transfer.
                caps = Counter(s["zones"].values())
                forced = Counter(r["zone"] for r in rows if r["pid"] in previous or r["pid"] in req)
                ties = Counter(r["zone"] for r in rows if r["pid"] in elig-req)
                max_matches = sum(min(caps[g],forced[g]) for g in caps)+min(k-len(req),sum(min(ties[g],max(0,caps[g]-forced[g])) for g in caps))
                require(max(0,n-max_matches,d0-2*s["move_budget"])<=dstar<=d0,"Invalid mismatch reference bound")
                delta = step["f"][4]-dstar
                regret += delta
                require(best==raw==a["priority_optimum"] and d0==a["locked_mismatch"] and a["allowance"]==allowance,
                        "Guard reference differs")
                require(0<=delta<=allowance and step["f"][4]<=d0 and regret<=limit and a["mismatch_upper"]==min(d0,dstar+allowance),"Matching budget exceeded")
                require((a["regret"],a["cumulative_regret"],a["cumulative_occupied"],a["cumulative_limit"])==(delta,regret,occupied,limit),"Cumulative guard accounting differs")
                exposure = 0
                if config.forecast_tie:
                    for p,b in step["assignment"].items():
                        g = s["zones"][b]
                        if g!=s["patients"][p]["zone"]:
                            spent = t-admitted[p] if p in previous else 0
                            exposure += design["forecast"][group(s["patients"][p]["scores"][0])][spent]*(100+pressure[g])
                require(a["forecast_cost"]==exposure,"Forecast exposure differs")
                if name==PRIMARY and status[name]["guard_steps"]%127==0:
                    ref = _solve(rows,s["zones"],previous,s["move_budget"])
                    require(ref["status"]=="OPTIMAL" and ref["f"][1]==raw and ref["f"][4]==dstar,"Independent reference mismatch")
                    require((step["f"][5]<ref["f"][5] if delta>0 else step["f"][5]==ref["f"][5]),"Guard movement property differs")
                    counts["independent_state_references"] += 1
                status[name]["guard_steps"] += 1
                status[name]["protected_steps"] += int(protected)
                status[name]["positive_regret_steps"] += int(delta>0)
                status[name]["regret_patient_steps"] += delta
                status[name]["occupied_patient_steps"] += n
            for p in step["new"]:
                admitted[p] = t
            previous = step["assignment"]
            counts["decisions"] += 1
        require(metrics["high_score_moves"]==high_moves and metrics["repeat_moves"]==sum(max(0,x-1) for x in moved.values()) and metrics["priority_loss_steps"]==loss_steps,"Additional metrics differ")
        status[name]["fallbacks"] += metrics["fallback_count"]
        status[name]["priority_loss_steps"] += loss_steps
        counts["trajectories"] += 1
    require(seen=={(s,n) for s in scenarios for n in METHODS},"Unpaired results")
    require(status["current"]["fallbacks"]==status["current"]["priority_loss_steps"]==0,"Original model unresolved")
    for n,ms in summarize(result["runs"]).items():
        for metric,value in ms.items():
            close(value,result["summary"][n][metric])
    return result,scenarios,dict(scenarios=len(scenarios),**counts,by_method={n:dict(v) for n,v in status.items()})


def subset(result,scenarios,condition):
    s = {sid:value for sid,value in scenarios.items() if condition(value)}
    runs = [r for r in result["runs"] if r["scenario"] in s]
    return dict(methods=result["methods"],runs=runs,summary=summarize(runs)),s


def direct_difference(stats,method,reference):
    """Both methods were paired to current in the same event seed clusters."""
    a,b = stats["comparisons_to_current"][method],stats["comparisons_to_current"][reference]
    result = {}
    for metric in a:
        vals = np.array([a[metric]["seed_differences"][seed]-b[metric]["seed_differences"][seed] for seed in sorted(a[metric]["seed_differences"])])
        draw = np.random.default_rng(20261220).integers(0,len(vals),size=(10000,len(vals)))
        boot = vals[draw].mean(axis=1)
        result[metric] = dict(difference=float(vals.mean()),ci95=[float(v) for v in np.quantile(boot,[.025,.975])],lower_95=float(np.quantile(boot,.05)),upper_95=float(np.quantile(boot,.95)))
    return result


def analyze(result,scenarios):
    stats = paired_stats(result,scenarios,PRIMARY)
    alt = paired_stats(result,scenarios,"pressure_90")
    groups = {}
    for level in LOADS:
        sub,ss = subset(result,scenarios,lambda s:s["level"]==level)
        substats = paired_stats(sub,ss,PRIMARY)
        groups[level] = dict(summary=sub["summary"],statistics=substats,
                             queue_vs_fixed=direct_difference(substats,PRIMARY,"budget_010"))
    by_beds = {}
    by_size_load = {}
    for beds in sorted({len(s["zones"]) for s in scenarios.values()}):
        sub,ss = subset(result,scenarios,lambda s:len(s["zones"])==beds)
        by_beds[str(beds)] = dict(summary=sub["summary"],statistics=paired_stats(sub,ss,PRIMARY))
        for level in LOADS:
            r,sc = subset(result,scenarios,lambda s:len(s["zones"])==beds and s["level"]==level)
            offered = [s["offered_load"] for s in sc.values()]
            by_size_load[f"{beds}-{level}"] = dict(summary=r["summary"],scenarios=len(sc),application_count=mean(s["application_count"] for s in sc.values()),
                                                   offered_mean=mean(offered),offered_range=[min(offered),max(offered)])
    surge = groups["surge"]["statistics"]["comparisons_to_current"][PRIMARY]
    return dict(summary=result["summary"],statistics=stats,pressure90_acceptance=alt["acceptance"],
                queue_vs_fixed=direct_difference(stats,PRIMARY,"budget_010"),by_load=groups,by_beds=by_beds,by_size_load=by_size_load,
                surge_move_rate_nonincrease=surge["moves_per_100_patient_days"].get("ratio_upper_95",float("inf"))<=1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage",choices=("confirmation","capacity_sensitivity","all"),default="all")
    args = parser.parse_args()
    pool,design,protocol = freeze()
    clinical = clinical_check()
    checked = dict(status="passed",clinical=clinical,stages={},environment=dict(python=sys.version.split()[0],numpy=np.__version__,ortools=ortools.__version__),
                   source_sha256={p.name:sha(p) for p in (Path(__file__),Path(__file__).with_name("prepare_pressure_confirmation_cohort.py"),Path(__file__).with_name("prepare_stability_cohort.py"),Path(__file__).with_name("run_experiment.py"),Path(__file__).parents[1]/"case_study"/"research_model.py")})
    analysis = {}
    for stage in SPECS if args.stage=="all" else (args.stage,):
        result,scenarios,counts = audit(stage,pool,design)
        checked["stages"][stage] = counts
        analysis[stage] = analyze(result,scenarios)
        print(stage,counts["scenarios"],counts["decisions"],analysis[stage]["statistics"]["acceptance"],flush=True)
    suffix = "" if args.stage=="all" else f"_{args.stage}"
    save(OUT/f"validation{suffix}.json",checked)
    save(OUT/f"statistics{suffix}.json",analysis)


if __name__=="__main__":
    main()
