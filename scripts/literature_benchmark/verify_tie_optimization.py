"""Independent trace audit, development selection and paired tie-rule analysis."""
from __future__ import annotations

import argparse
from collections import Counter
from math import ceil, isfinite
from pathlib import Path
from statistics import mean, median
from time import perf_counter
import zipfile

import numpy as np

from evaluation import check_assignment, evaluate_trace, scenario_digest, score_at, state_rows
from run_tie_optimization import (OUT, PREVIOUS, COHORT, BASE, RULES, QUALITY, DEV_TARGET, SPECS,
                                  prepare, fresh_pool, scenario_records, methods_for, add_features, make_policy, sha, load, save)
from run_stability_benchmark import CONFIGS, HIGH, MARGINS, group, pressure_for, summarize
from pressure_model import PressureGuardedPolicy as CPPressure
from stability_model import locked_min_mismatch, priority_cutoff
from verify_experiment import direct_totals
from verify_stability_benchmark import close, require


def clinical_check():
    fresh=load(COHORT)
    m,profiles=fresh["metadata"],fresh["profiles"]
    require(all(m["validation"].values()) and m["candidate_subject_offset"]==5500 and m["candidate_subject_limit"]==3000,"Fresh clinical extraction failed")
    for key in ("fresh_candidate_overlap_with_prior_candidates","fresh_complete_overlap_with_prior_candidates","fresh_complete_overlap_with_prior_complete","fresh_candidate_overlap_with_original_exclusions"):
        require(m[key]==0,"Clinical subject overlap")
    require(len(profiles)==m["counts"]["complete_unique_subjects"]==len({p["profile_id"] for p in profiles}),"Fresh pool count differs")
    require(all(set(p)=={"profile_id","zone","scores","residual_hours"} and len(p["scores"])==7 and all(type(v) is int and 0<=v<=12 for v in p["scores"]) and isfinite(p["residual_hours"]) and p["residual_hours"]>0 for p in profiles),"Malformed clinical records")
    root=OUT.parents[1]
    with zipfile.ZipFile(root/"mimic-iv-3.1.zip") as archive:
        for src in m["source_members"].values():
            member=archive.getinfo(src["member"])
            require(member.CRC==src["zip_crc32"] and member.file_size==src["zipped_member_uncompressed_bytes"],"Clinical source CRC differs")
    for v in m["prior_cohorts"]:
        require(v["profiles_reconstructed_exactly"] and v["fresh_candidate_subject_overlap_count"]==0 and sha(root/v["path"])==v["sha256"],"Previous cohort hash or reconstruction differs")
    for name,path in (("archive_file_sha256",root/"icu-scheduling-archive-work/artifacts/sofa_sample/sofa_sample.json"),("ward_audit_file_sha256",root/"output/icu_case_30_20_20261112/ward_cohort_audit.json")):
        require(sha(path)==m["exclusions"][name],"Prior exclusion file changed")
    return dict(profiles=len(profiles),snapshots=7*len(profiles),candidate_ranks=[5501,8500],overlap=0)


def original_values(f):
    return [f[i] for i in (0,1,4,5)]


def tie_score(name,rows,zones,previous,assignment,M,pressure):
    """Independent fourth objective computation from individual assignments."""
    if name==BASE:
        return 0
    rule,_=RULES[name]
    _,required,eligible,_=priority_cutoff(rows,zones,previous)
    cutoff=eligible-required
    L=A=P=F=C=O=0
    for r in rows:
        p=r["pid"]
        if p not in assignment:
            continue
        g=zones[assignment[p]]
        optional=p in cutoff and p not in previous
        mismatch=g!=r["zone"]
        if optional:
            L+=r["tie_los_steps"]
            A+=r["wait_steps"]
            if mismatch:
                O+=r["overflow_cost"]+(r["release_cost"] if rule=="overflow_release" else 0)
        if p in previous and assignment[p]!=previous[p] and r["move_count"]>0:
            P+=1
        if mismatch:
            F+=r["horizon_cost"]*(1+pressure[g]//100)
            C+=r["horizon_cost"]*r["correction_risk"]
    return {"short":L,"fifo":-A,"short_fifo":L-A,"repeat":P,"short_repeat":L+P,"lookahead":L+F+10*P,"correction":L+C+10*P,"overflow":O,"overflow_release":O}[rule]


def states(s,run):
    """State histories reconstructed before each decision, including previous moves."""
    prev=dict(s["initial"])
    admitted={p:0 for p in prev}
    moves=Counter()
    occupied=regret=0
    for step in run["trace"]:
        t=step["t"]
        prev={p:b for p,b in prev.items() if p not in step["departures"]}
        rows=state_rows(s,t,prev,admitted)
        yield t,rows,prev,dict(admitted),moves.copy(),occupied,regret,step
        if step.get("guard") is not None:
            occupied=step["guard"]["cumulative_occupied"]
            regret=step["guard"]["cumulative_regret"]
        moved=[p for p,b in prev.items() if step["assignment"][p]!=b]
        moves.update(moved)
        admitted.update({p:t for p in step["new"]})
        prev=step["assignment"]


def audit(stage,pool,design,protocol):
    result=load(OUT/f"{stage}.json")
    require(result["manifest"]["protocol_sha256"]==sha(OUT/"protocol.json"),"Frozen plan fingerprint differs")
    if stage!="development":
        require(result["manifest"]["selection_sha256"]==sha(OUT/"selection.json"),"Frozen selection fingerprint differs")
    for name,value in result["manifest"]["source_sha256"].items():
        require(sha(Path(__file__).with_name(name))==value,"Simulation source changed")
    expected={r["id"]:r["sha256"] for r in scenario_records(pool,design,stage)}
    scenarios={}
    for item in result["scenarios"]:
        s=item["scenario"]
        s["zones"]={int(b):g for b,g in s["zones"].items()}
        require(scenario_digest(s)==item["sha256"]==expected[item["id"]],"Scenario differs from frozen data")
        require(len({p["profile_id"] for p in s["patients"].values()})==len(s["patients"]),"Repeated clinical subject within scenario")
        scenarios[item["id"]]=s
    require(set(scenarios)==set(expected) and tuple(result["methods"])==methods_for(stage),"Missing scenario or method")
    seen=set()
    counts=Counter()
    by_method={n:Counter() for n in result["methods"]}
    for run in result["runs"]:
        name,sid=run["method"],run["scenario"]
        require((sid,name) not in seen,"Duplicate trajectory")
        seen.add((sid,name))
        s=scenarios[sid]
        m=run["metrics"]
        recomputed=evaluate_trace(s,run["trace"],s["move_budget"],HIGH)
        for metric,value in recomputed.items():
            if isinstance(value,(int,float)) or value is None:
                close(value,m[metric])
        direct_totals(s,run["trace"],m,HIGH)
        require(m["fallback_count"]==0 and m["priority_loss_steps"]==0,"Policy fallback or priority loss")
        moved=Counter()
        high_moves=0
        pressure=pressure_for(s,design)
        for t,rows,prev,admitted,history,occupied,regret,step in states(s,run):
            add_features(rows,s,design,protocol,prev,admitted,t,history,name)
            f=check_assignment(rows,s["zones"],prev,s["move_budget"],step["assignment"])
            require(f==step["f"],"Independent objective differs")
            k,req,elig,best=priority_cutoff(rows,s["zones"],prev)
            require(f[1]==best and step["priority_loss"]==0,"Raw priority differs")
            changes=[p for p,b in prev.items() if step["assignment"][p]!=b]
            moved.update(changes)
            high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
            if name!= "current":
                a=step["guard"]
                n=f[0]
                limit=(occupied+n)//100
                protected=len(rows)>len(s["zones"])
                allowance=0 if protected else min(limit-regret,ceil(.025*n))
                d0=locked_min_mismatch(rows,s["zones"],prev,k,req,elig)
                delta=f[4]-a["minimum_mismatch"]
                by_id={r["pid"]:r for r in rows}
                h=sum(by_id[p]["remaining_est_steps"]*(100+pressure[s["zones"][b]]) for p,b in step["assignment"].items() if by_id[p]["zone"]!=s["zones"][b])
                require(a["priority_optimum"]==best and a["locked_mismatch"]==d0 and a["pressure_protected"]==protected and a["forecast_cost"]==h,"Independent guard fields differ")
                require(a["allowance"]==allowance and a["mismatch_upper"]==min(d0,a["minimum_mismatch"]+allowance) and 0<=delta<=allowance and f[4]<=d0 and regret+delta<=limit,"Tie policy changed matching budget")
                require((a["cumulative_occupied"],a["cumulative_regret"],a["cumulative_limit"],a["regret"])==(occupied+n,regret+delta,limit,delta),"Cumulative budget accounting differs")
                if name in RULES:
                    require(tie_score(name,rows,s["zones"],prev,step["assignment"],s["move_budget"],pressure)==step["solver_stats"]["tie_cost"],"Independent fourth objective differs")
                    by_method[name]["tie_steps"]+=1
                by_method[name]["protected_steps"]+=int(protected)
                by_method[name]["guard_steps"]+=1
            by_method[name]["decisions"]+=1
            counts["decisions"]+=1
        require(m["repeat_moves"]==sum(max(0,v-1) for v in moved.values()) and m["high_score_moves"]==high_moves,"Independent transfer metrics differ")
        counts["trajectories"]+=1
    require(seen=={(sid,name) for sid in scenarios for name in result["methods"]},"Unpaired trajectories")
    for name,row in summarize(result["runs"]).items():
        for k,v in row.items():
            close(v,result["summary"][name][k])
    return result,scenarios,dict(scenarios=len(scenarios),**counts,by_method={k:dict(v) for k,v in by_method.items()})


def same_state(name,s,design,protocol,state):
    t,base_rows,prev,admitted,history,occupied,regret,step=state
    rows=[dict(r) for r in base_rows]
    policy=make_policy(name,s,design) if name!="pressure_queue" else CPPressure(CONFIGS["budget_010"],pressure_for(s,design),"pressure_queue")
    policy.total_occupied=occupied
    policy.total_regret=regret
    start=perf_counter()
    if name in (BASE,"pressure_queue"):
        for r in rows:
            p=r["pid"]
            r["remaining_est_steps"]=design["forecast"][group(s["patients"][p]["scores"][0])][t-admitted[p] if p in prev else 0]
    else:
        add_features(rows,s,design,protocol,prev,admitted,t,history,name)
    assembly=perf_counter()-start
    assignment=policy(rows,s["zones"],prev,s["move_budget"])
    total=perf_counter()-start
    f=check_assignment(rows,s["zones"],prev,s["move_budget"],assignment)
    require(original_values(f)==original_values(step["f"]) and policy.last_audit==step["guard"],"Original same-state objectives/audit changed")
    j=None
    if name in RULES:
        pressure=pressure_for(s,design)
        actual=tie_score(name,rows,s["zones"],prev,assignment,s["move_budget"],pressure)
        original=tie_score(name,rows,s["zones"],prev,step["assignment"],s["move_budget"],pressure)
        require(actual==policy.last_stats["tie_cost"] and actual<=original,"Fourth objective not optimized relative to original plan")
        j=dict(original=original,chosen=actual)
    return dict(seconds=total,feature_seconds=assembly,assignment_equal=assignment==step["assignment"],tie=j,
                solver_stats=getattr(policy,"last_stats",{}))


def timings(result,scenarios,design,protocol,names):
    # Fix a sample before looking at timings: first three seeds, high/surge,
    # and four decision times. Include feature computation for both methods.
    seeds=sorted({s["seed"] for s in scenarios.values()})[:3]
    cases=[]
    for run in result["runs"]:
        if run["method"]!=BASE:
            continue
        sid=run["scenario"]
        s=scenarios[sid]
        if s["seed"] in seeds and s["level"] in ("high","surge"):
            for st in states(s,run):
                if st[0] in (8,25,45,59):
                    cases.append((sid,s,st))
    rows=[]
    for i,(sid,s,st) in enumerate(cases):
        reps=[]
        for rep in range(3):
            order=list(names)
            shift=(i+rep)%len(order)
            order=order[shift:]+order[:shift]
            if rep%2:
                order.reverse()
            reps.append({n:same_state(n,s,design,protocol,st) for n in order})
        rows.append(dict(scenario=sid,t=st[0],beds=len(s["zones"]),results=reps))
    summary={}
    ref=np.array([median(rec[BASE]["seconds"] for rec in x["results"]) for x in rows])
    for name in names:
        times=np.array([median(rec[name]["seconds"] for rec in x["results"]) for x in rows])
        summary[name]=dict(states=len(rows),median_ms=float(1000*np.median(times)),p95_ms=float(1000*np.quantile(times,.95)),
                           median_paired_time_ratio=float(np.median(times/ref)),same_assignment=int(sum(x["results"][0][name]["assignment_equal"] for x in rows)))
    return dict(status="passed",summary=summary,cases=rows,repetitions=3,includes_feature_seconds=True)


def subset(result,scenarios,condition):
    ss={sid:s for sid,s in scenarios.items() if condition(s)}
    runs=[r for r in result["runs"] if r["scenario"] in ss]
    return dict(methods=result["methods"],runs=runs,summary=summarize(runs)),ss


def qualify(m,b,overall,original,speed):
    return (m["matching_rate"]-b["matching_rate"]>=QUALITY["matching"] and m["admission_rate"]-b["admission_rate"]>=QUALITY["admission"]
            and m["high_mean_wait_h"]-b["high_mean_wait_h"]<=QUALITY["high_wait"]
            and overall["weighted_wait_h_per_applicant"]-original["weighted_wait_h_per_applicant"]<=QUALITY["overall_weighted_wait"]
            and speed<=DEV_TARGET["max_median_time_ratio"] and m["fallback_count"]==0 and m["priority_loss_steps"]==0)


def select(result,scenarios,timing):
    heavy,_=subset(result,scenarios,lambda s:s["level"] in ("high","surge"))
    b=heavy["summary"][BASE]
    all_base=result["summary"][BASE]
    candidates={}
    for name in RULES:
        m=heavy["summary"][name]
        wait_ratio=m["weighted_wait_h_per_applicant"]/b["weighted_wait_h_per_applicant"]
        move_ratio=m["moves_per_100_patient_days"]/b["moves_per_100_patient_days"]
        safe=qualify(m,b,result["summary"][name],all_base,timing["summary"][name]["median_paired_time_ratio"])
        joint=safe and 1-move_ratio>=DEV_TARGET["min_move_reduction"] and b["weighted_wait_h_per_applicant"]-m["weighted_wait_h_per_applicant"]>=DEV_TARGET["min_weighted_wait_reduction"]
        candidates[name]=dict(safeguards_passed=safe,joint_target_passed=joint,wait_ratio=wait_ratio,move_ratio=move_ratio,
                              matching_delta=m["matching_rate"]-b["matching_rate"],high_wait_delta=m["high_mean_wait_h"]-b["high_mean_wait_h"],
                              time_ratio=timing["summary"][name]["median_paired_time_ratio"])
    eligible=[n for n,c in candidates.items() if c["joint_target_passed"]]
    broad=[n for n,c in candidates.items() if c["safeguards_passed"]]
    options=eligible or broad
    chosen=min(options,key=lambda n:(max(candidates[n]["wait_ratio"],candidates[n]["move_ratio"]),heavy["summary"][n]["weighted_wait_h_per_applicant"],n)) if options else BASE
    return dict(chosen=chosen,joint_target_met=bool(eligible),qualified=eligible,candidates=candidates,high_load_summary=heavy["summary"],overall_summary=result["summary"])


def analyze_pair(result,scenarios,method,reference):
    lookup={(r["scenario"],r["method"]):r["metrics"] for r in result["runs"]}
    seeds=sorted({s["seed"] for s in scenarios.values()})
    draw=np.random.default_rng(20261221).integers(0,len(seeds),size=(25000,len(seeds)))
    out={}
    for metric in ("matching_rate","admission_rate","high_mean_wait_h","weighted_wait_h_per_applicant","moves_per_100_patient_days","repeat_moves","high_score_moves","p90_wait_h"):
        a=[]; b=[]
        for seed in seeds:
            ids=[sid for sid,s in scenarios.items() if s["seed"]==seed and lookup[sid,method][metric] is not None and lookup[sid,reference][metric] is not None]
            require(bool(ids),f"No paired observation in seed {seed}, {metric}")
            a.append(mean(lookup[sid,method][metric] for sid in ids))
            b.append(mean(lookup[sid,reference][metric] for sid in ids))
        a,b=np.array(a),np.array(b)
        diff=a-b
        boot=diff[draw].mean(axis=1)
        x=dict(candidate_mean=float(a.mean()),reference_mean=float(b.mean()),difference=float(diff.mean()),
               lower_95=float(np.quantile(boot,.05)),upper_95=float(np.quantile(boot,.95)),ci95=[float(v) for v in np.quantile(boot,[.025,.975])],
               seed_differences={str(s):float(v) for s,v in zip(seeds,diff)})
        if metric=="moves_per_100_patient_days" and b.mean()>0 and np.all(b[draw].mean(axis=1)>0):
            ratio=a[draw].mean(axis=1)/b[draw].mean(axis=1)
            x.update(ratio=float(a.mean()/b.mean()),ratio_upper_95=float(np.quantile(ratio,.95)))
        out[metric]=x
    return out


def analyze(result,scenarios,chosen):
    comparisons={n:analyze_pair(result,scenarios,chosen,n) for n in result["methods"] if n!=chosen}
    heavy,hs=subset(result,scenarios,lambda s:s["level"] in ("high","surge"))
    high={n:analyze_pair(heavy,hs,chosen,n) for n in result["methods"] if n!=chosen}
    h=high[BASE]
    overall=comparisons[BASE]
    checks=dict(high_waiting_reduction=h["weighted_wait_h_per_applicant"]["upper_95"]<0,high_move_reduction=h["moves_per_100_patient_days"]["upper_95"]<0,
                overall_matching=overall["matching_rate"]["lower_95"]>=QUALITY["matching"],overall_admission=overall["admission_rate"]["lower_95"]>=QUALITY["admission"],
                overall_high_priority_wait=overall["high_mean_wait_h"]["upper_95"]<=QUALITY["high_wait"],overall_weighted_wait=overall["weighted_wait_h_per_applicant"]["upper_95"]<=QUALITY["overall_weighted_wait"])
    by_load={}
    for level in sorted({s["level"] for s in scenarios.values()}):
        r,s=subset(result,scenarios,lambda x:x["level"]==level)
        by_load[level]=dict(summary=r["summary"],against_default=analyze_pair(r,s,chosen,BASE),against_cp=analyze_pair(r,s,chosen,"pressure_queue"))
    by_size={}
    by_size_load={}
    for beds in sorted({len(s["zones"]) for s in scenarios.values()}):
        r,s=subset(result,scenarios,lambda x:len(x["zones"])==beds)
        heavy_r,heavy_s=subset(r,s,lambda x:x["level"] in ("high","surge"))
        by_size[str(beds)]=dict(summary=r["summary"],against_default=analyze_pair(r,s,chosen,BASE),
                                heavy_summary=heavy_r["summary"],heavy_against_default=analyze_pair(heavy_r,heavy_s,chosen,BASE))
        for level in sorted({x["level"] for x in s.values()}):
            sub,ss=subset(r,s,lambda x:x["level"]==level)
            by_size_load[f"{beds}-{level}"]=dict(summary=sub["summary"],scenarios=len(ss))
    current=comparisons["current"]
    current_checks=dict(matching=current["matching_rate"]["lower_95"]>=MARGINS["matching_rate"],admission=current["admission_rate"]["lower_95"]>=MARGINS["admission_rate"],
                        high_wait=current["high_mean_wait_h"]["upper_95"]<=MARGINS["high_mean_wait_h"],weighted_wait=current["weighted_wait_h_per_applicant"]["upper_95"]<=MARGINS["weighted_wait_h_per_applicant"],
                        move_rate=current["moves_per_100_patient_days"].get("ratio",1)<=1-MARGINS["move_reduction"] and current["moves_per_100_patient_days"].get("ratio_upper_95",1)<1)
    high_safeguards=dict(matching=h["matching_rate"]["lower_95"]>=QUALITY["matching"],admission=h["admission_rate"]["lower_95"]>=QUALITY["admission"],
                         high_wait=h["high_mean_wait_h"]["upper_95"]<=QUALITY["high_wait"])
    return dict(summary=result["summary"],comparisons=comparisons,high_load_summary=heavy["summary"],high_load_comparisons=high,by_load=by_load,by_size=by_size,by_size_load=by_size_load,
                high_load_safeguards=high_safeguards,
                acceptance=checks,against_original_acceptance=current_checks,seed_clusters=len({s["seed"] for s in scenarios.values()}),bootstrap_draws=25000)


def replay(result,scenarios,design,protocol,chosen):
    count=Counter()
    for run in result["runs"]:
        if run["method"] not in (BASE,chosen):
            continue
        s=scenarios[run["scenario"]]
        for st in states(s,run):
            if run["method"]==BASE:
                test=same_state(chosen,s,design,protocol,st)
                count["verified_original_objectives"]+=1
                count["identical_assignments"]+=int(test["assignment_equal"])
                count["strictly_improved_fourth_cost"]+=int(test["tie"]["chosen"]<test["tie"]["original"])
                count["equal_fourth_cost"]+=int(test["tie"]["chosen"]==test["tie"]["original"])
            else:
                # A changed tie may create new states. Re-solve each such
                # realized state with the independent original exact method.
                same_state(BASE,s,design,protocol,st)
                count["candidate_own_states_verified_against_default"]+=1
    return dict(count)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=("development","confirmation","capacity_sensitivity","all"))
    args=parser.parse_args()
    dev,design,protocol=prepare()
    check=clinical_check()
    if args.stage=="development":
        result,s,validation=audit("development",dev,design,protocol)
        speed=timings(result,s,design,protocol,result["methods"])
        chosen=select(result,s,speed)
        save(OUT/"development_validation.json",dict(status="passed",**validation,clinical=check))
        save(OUT/"development_timing.json",speed)
        save(OUT/"selection.json",chosen)
        print("Frozen selection",chosen["chosen"],"joint target",chosen["joint_target_met"],"qualified",chosen["qualified"],flush=True)
        for n,v in chosen["candidates"].items():
            print(n,v,flush=True)
        return
    selection=load(OUT/"selection.json")
    old_result=load(OUT/"development.json")
    old_scenarios={r["id"]:r["scenario"] for r in old_result["scenarios"]}
    require(load(OUT/"development_validation.json")["status"]=="passed" and
            select(old_result,old_scenarios,load(OUT/"development_timing.json"))==selection,"Frozen development selection no longer reproduces")
    chosen=selection["chosen"]
    if chosen==BASE:
        raise RuntimeError("No distinct safe tie rule selected")
    for stage in ("confirmation","capacity_sensitivity") if args.stage=="all" else (args.stage,):
        result,s,validation=audit(stage,fresh_pool(),design,protocol)
        stats=analyze(result,s,chosen)
        proof=replay(result,s,design,protocol,chosen)
        speed=timings(result,s,design,protocol,(BASE,chosen,"pressure_queue"))
        stats["acceptance"]["same_state_time_ratio"]=speed["summary"][chosen]["median_paired_time_ratio"]<=DEV_TARGET["max_median_time_ratio"]
        save(OUT/f"{stage}_validation.json",dict(status="passed",clinical=check,**validation,replay=proof))
        save(OUT/f"{stage}_statistics.json",stats)
        save(OUT/f"{stage}_timing.json",speed)
        print(stage,stats["acceptance"],proof,flush=True)


if __name__=="__main__":
    main()
