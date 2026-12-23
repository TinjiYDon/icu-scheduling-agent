"""Second tie-development audit and independent fourth-cohort validation."""
from __future__ import annotations

import argparse
from collections import Counter
from math import ceil, isfinite
from pathlib import Path
from statistics import mean, median
from time import perf_counter
import zipfile

import numpy as np

from evaluation import check_assignment, evaluate_trace, scenario_digest, score_at
from run_stability_benchmark import HIGH, group, pressure_for, summarize, save, load
from run_tie_refinement import (OUT, PRIOR, COHORT, BASE, FIRST, REF_RULES, SPECS, prepare, methods_for, features, policy_for, scenarios_for, sha)
from run_tie_optimization import QUALITY, DEV_TARGET, add_features as old_features
from stability_model import locked_min_mismatch, priority_cutoff
from verify_tie_optimization import states, subset, analyze_pair, original_values, tie_score
from verify_experiment import direct_totals
from verify_stability_benchmark import close, require


def clinical_check():
    data=load(COHORT);m=data["metadata"];p=data["profiles"]
    require(all(m["validation"].values()) and m["candidate_rank_start_one_based"]==8501 and m["candidate_rank_end_one_based"]==11500,"Fourth cohort validation or range differs")
    for key in ("fresh_candidate_overlap_with_prior_candidates","fresh_complete_overlap_with_prior_candidates","fresh_complete_overlap_with_prior_complete","fresh_candidate_overlap_with_original_exclusions"):
        require(m[key]==0,"Clinical raw subject overlap")
    require(len(p)==m["counts"]["complete_unique_subjects"]==len({x["profile_id"] for x in p}),"Profile count mismatch")
    require(all(set(x)=={"profile_id","zone","scores","residual_hours"} and len(x["scores"])==7 and all(type(v) is int and 0<=v<=12 for v in x["scores"]) and isfinite(x["residual_hours"]) and x["residual_hours"]>0 for x in p),"Invalid profile")
    root=OUT.parents[1]
    for prior in m["prior_cohorts"]:
        require(prior["profiles_reconstructed_exactly"] and prior["fresh_candidate_subject_overlap_count"]==0 and sha(root/prior["path"])==prior["sha256"],"Prior cohort reconstruction/hash differs")
    with zipfile.ZipFile(root/"mimic-iv-3.1.zip") as archive:
        for src in m["source_members"].values():
            member=archive.getinfo(src["member"])
            require(member.CRC==src["zip_crc32"] and member.file_size==src["zipped_member_uncompressed_bytes"],"Raw source fingerprint differs")
    return dict(profiles=len(p),snapshots=7*len(p),prior_candidates_excluded=8500,raw_overlap=0)


def fill(rows,s,d,p,prev,admitted,t,history,name):
    if name in (BASE,FIRST):
        old_features(rows,s,d,p["old_protocol"],prev,admitted,t,history,name)
    else:
        features(rows,s,d,p,prev,admitted,t,history,name)


def cost(name,rows,s,prev,assign,pressure):
    if name==BASE:
        return 0
    alias=FIRST if name==FIRST else REF_RULES[name][0]
    return tie_score(alias,rows,s["zones"],prev,assign,s["move_budget"],pressure)


def audit(stage,pool,d,p,*,result_path=None,selection_path=None,expected_methods=None):
    result=load(result_path or OUT/f"{stage}.json")
    manifest=result["manifest"]
    require(manifest["protocol_sha256"]==sha(OUT/"protocol.json"),"Protocol hash differs")
    if stage!="development":
        require(manifest["selection_sha256"]==sha(selection_path or OUT/"selection.json"),"Selection hash differs")
    for name,value in manifest["source_sha256"].items():
        require(sha(Path(__file__).with_name(name))==value,"Frozen source changed")
    expected={r["id"]:r["sha256"] for r in scenarios_for(pool,d,stage)}
    scenarios={}
    for record in result["scenarios"]:
        s=record["scenario"];s["zones"]={int(b):g for b,g in s["zones"].items()}
        require(scenario_digest(s)==record["sha256"]==expected[record["id"]],"Scenario digest differs")
        require(len({x["profile_id"] for x in s["patients"].values()})==len(s["patients"]),"Repeated clinical subject")
        scenarios[record["id"]]=s
    require(set(scenarios)==set(expected) and tuple(result["methods"])==(expected_methods or methods_for(stage)),"Incomplete planned experiments")
    seen=set();counts=Counter();by_method={n:Counter() for n in result["methods"]}
    for r in result["runs"]:
        name,sid=r["method"],r["scenario"];s=scenarios[sid];m=r["metrics"]
        require((sid,name) not in seen,"Duplicate run");seen.add((sid,name))
        calculated=evaluate_trace(s,r["trace"],s["move_budget"],HIGH)
        for metric,value in calculated.items():
            if isinstance(value,(int,float)) or value is None:
                close(value,m[metric])
        direct_totals(s,r["trace"],m,HIGH)
        require(m["fallback_count"]==m["priority_loss_steps"]==0,"Fallback or priority loss")
        pressure=pressure_for(s,d);moved=Counter();high_moves=0
        for t,rows,prev,admitted,hist,occupied,regret,step in states(s,r):
            fill(rows,s,d,p,prev,admitted,t,hist,name)
            assignment=step["assignment"]
            f=check_assignment(rows,s["zones"],prev,s["move_budget"],assignment)
            k,req,elig,best=priority_cutoff(rows,s["zones"],prev)
            require(f==step["f"] and f[1]==best==step["guard"]["priority_optimum"],"Raw priority or physical objective mismatch")
            moved.update(p for p,b in prev.items() if assignment[p]!=b)
            high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p,b in prev.items() if assignment[p]!=b)
            a=step["guard"];n=f[0];limit=(occupied+n)//100;protected=len(rows)>len(s["zones"])
            allowance=0 if protected else min(limit-regret,ceil(.025*n))
            d0=locked_min_mismatch(rows,s["zones"],prev,k,req,elig)
            delta=f[4]-a["minimum_mismatch"]
            rr={x["pid"]:x for x in rows}
            H=sum(rr[q]["remaining_est_steps"]*(100+pressure[s["zones"][b]]) for q,b in assignment.items() if rr[q]["zone"]!=s["zones"][b])
            require(a["forecast_cost"]==H and a["locked_mismatch"]==d0 and a["pressure_protected"]==protected and a["allowance"]==allowance,"Guard fields differ")
            require(0<=delta<=allowance and f[4]<=d0 and regret+delta<=limit and a["mismatch_upper"]==min(d0,a["minimum_mismatch"]+allowance),"Matching budget differs")
            require((a["cumulative_occupied"],a["cumulative_regret"],a["cumulative_limit"],a["regret"])==(occupied+n,regret+delta,limit,delta),"Cumulative matching audit differs")
            if name!=BASE:
                st=step["solver_stats"]
                require(cost(name,rows,s,prev,assignment,pressure)==st["tie_cost"],"Fourth objective differs on realized trajectory")
                if name in REF_RULES:
                    require(st["tie_cost"]<=st["default_tie_cost"],"Refinement worsened fourth objective")
                    require((st["tie_cost"]<st["default_tie_cost"])==(st["path"]=="improved"),"Default-preservation choice differs")
                    by_method[name][st["path"]]+=1
            counts["decisions"]+=1
        require(m["high_score_moves"]==high_moves and m["repeat_moves"]==sum(max(0,x-1) for x in moved.values()),"Transfer metric differences")
        counts["trajectories"]+=1
    require(seen=={(sid,n) for sid in scenarios for n in result["methods"]},"Unpaired runs")
    for name,values in summarize(result["runs"]).items():
        for k,value in values.items():
            close(value,result["summary"][name][k])
    return result,scenarios,dict(scenarios=len(scenarios),**counts,by_method={n:dict(v) for n,v in by_method.items()})


def same_state(name,s,d,p,state,policy_builder=policy_for):
    t,base_rows,prev,admitted,history,occupied,regret,step=state
    rows=[dict(r) for r in base_rows]
    policy=policy_builder(name,s,d);policy.total_occupied=occupied;policy.total_regret=regret
    started=perf_counter()
    if name==BASE:
        for r in rows:
            q=r["pid"];r["remaining_est_steps"]=d["forecast"][group(s["patients"][q]["scores"][0])][t-admitted[q] if q in prev else 0]
    else:
        fill(rows,s,d,p,prev,admitted,t,history,name)
    assignment=policy(rows,s["zones"],prev,s["move_budget"])
    seconds=perf_counter()-started
    f=check_assignment(rows,s["zones"],prev,s["move_budget"],assignment)
    require(original_values(f)==original_values(step["f"]) and policy.last_audit==step["guard"],"Refinement changed original optimum")
    info=dict(seconds=seconds,identical_assignment=assignment==step["assignment"],solver_stats=policy.last_stats)
    if name in REF_RULES:
        new=cost(name,rows,s,prev,assignment,pressure_for(s,d))
        old=cost(name,rows,s,prev,step["assignment"],pressure_for(s,d))
        require(new==policy.last_stats["tie_cost"] and new<=old,"Refined tie objective worsens")
        info["new_tie_cost"]=new;info["old_tie_cost"]=old
    return info


def timings(result,s,d,p,names,policy_builder=policy_for):
    seeds=sorted({v["seed"] for v in s.values()})[:3]
    records=[]
    for r in result["runs"]:
        if r["method"]!=BASE:continue
        sid=r["scenario"];scenario=s[sid]
        if scenario["seed"] not in seeds or scenario["level"] not in ("high","surge"):continue
        for st in states(scenario,r):
            if st[0] not in (8,25,45,59):continue
            repeats=[]
            for rep in range(3):
                names_order=list(names);shift=(len(records)+rep)%len(names_order);names_order=names_order[shift:]+names_order[:shift]
                if rep%2:names_order.reverse()
                repeats.append({n:same_state(n,scenario,d,p,st,policy_builder) for n in names_order})
            records.append(dict(scenario=sid,t=st[0],results=repeats))
    baseline=np.array([median(v[BASE]["seconds"] for v in r["results"]) for r in records])
    summary={}
    for n in names:
        a=np.array([median(v[n]["seconds"] for v in r["results"]) for r in records])
        summary[n]=dict(states=len(records),median_ms=float(1000*np.median(a)),p95_ms=float(1000*np.quantile(a,.95)),median_paired_time_ratio=float(np.median(a/baseline)))
    return dict(status="passed",summary=summary,cases=records,repetitions=3)


def select(result,s,timing):
    heavy,hs=subset(result,s,lambda x:x["level"] in ("high","surge"))
    b=heavy["summary"][BASE];whole=result["summary"][BASE]
    seeds=sorted({x["seed"] for x in hs.values()});halves=[set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:])]
    half_summaries=[subset(heavy,hs,lambda x:x["seed"] in half)[0]["summary"] for half in halves]
    candidates={}
    for name in REF_RULES:
        m=heavy["summary"][name];overall=result["summary"][name]
        wait_drop=b["weighted_wait_h_per_applicant"]-m["weighted_wait_h_per_applicant"]
        move_drop=1-m["moves_per_100_patient_days"]/b["moves_per_100_patient_days"]
        time_ratio=timing["summary"][name]["median_paired_time_ratio"]
        safe=(m["matching_rate"]-b["matching_rate"]>=QUALITY["matching"] and m["admission_rate"]-b["admission_rate"]>=QUALITY["admission"] and m["high_mean_wait_h"]-b["high_mean_wait_h"]<=QUALITY["high_wait"] and overall["weighted_wait_h_per_applicant"]-whole["weighted_wait_h_per_applicant"]<=QUALITY["overall_weighted_wait"] and time_ratio<=2 and m["fallback_count"]==m["priority_loss_steps"]==0)
        half_diffs=[dict(wait=part[name]["weighted_wait_h_per_applicant"]-part[BASE]["weighted_wait_h_per_applicant"],moves=part[name]["moves_per_100_patient_days"]-part[BASE]["moves_per_100_patient_days"]) for part in half_summaries]
        joint=safe and wait_drop>=.025 and move_drop>=.02 and all(x["wait"]<=0 and x["moves"]<=0 for x in half_diffs)
        directional=safe and wait_drop>0 and move_drop>0
        candidates[name]=dict(safeguards=safe,qualified=joint,directional=directional,wait_drop=wait_drop,move_drop=move_drop,
                              half_differences=half_diffs,score=min(wait_drop/.025,move_drop/.02),time_ratio=time_ratio)
    good=[n for n,x in candidates.items() if x["qualified"]];directional=[n for n,x in candidates.items() if x["directional"]]
    options=good or directional
    chosen=max(options,key=lambda n:(candidates[n]["score"],candidates[n]["wait_drop"],n)) if options else None
    return dict(chosen=chosen,joint_development_target=bool(good),qualified=good,directional=directional,candidates=candidates,high_load_summary=heavy["summary"],overall_summary=result["summary"])


def analyze(result,s,chosen):
    overall={n:analyze_pair(result,s,chosen,n) for n in result["methods"] if n!=chosen}
    heavy,hs=subset(result,s,lambda x:x["level"] in ("high","surge"))
    high={n:analyze_pair(heavy,hs,chosen,n) for n in result["methods"] if n!=chosen}
    x=overall[BASE];h=high[BASE]
    checks=dict(high_waiting_reduction=h["weighted_wait_h_per_applicant"]["upper_95"]<0,high_move_reduction=h["moves_per_100_patient_days"]["upper_95"]<0,
                overall_matching=x["matching_rate"]["lower_95"]>=QUALITY["matching"],overall_admission=x["admission_rate"]["lower_95"]>=QUALITY["admission"],
                overall_high_priority_wait=x["high_mean_wait_h"]["upper_95"]<=QUALITY["high_wait"],overall_weighted_wait=x["weighted_wait_h_per_applicant"]["upper_95"]<=QUALITY["overall_weighted_wait"])
    by_load={};by_size_load={}
    for level in sorted({v["level"] for v in s.values()}):
        r,ss=subset(result,s,lambda y:y["level"]==level)
        by_load[level]=dict(summary=r["summary"],against_default=analyze_pair(r,ss,chosen,BASE),against_first=analyze_pair(r,ss,chosen,FIRST))
        for beds in sorted({len(v["zones"]) for v in ss.values()}):
            sub,_=subset(r,ss,lambda y:len(y["zones"])==beds)
            by_size_load[f"{beds}-{level}"]=sub["summary"]
    return dict(summary=result["summary"],comparisons=overall,high_load_summary=heavy["summary"],high_load_comparisons=high,acceptance=checks,by_load=by_load,by_size_load=by_size_load,seed_clusters=len({x["seed"] for x in s.values()}),bootstrap_draws=25000)


def replay(result,s,d,p,chosen,policy_builder=policy_for):
    count=Counter()
    for r in result["runs"]:
        name=r["method"]
        if name not in (BASE,chosen):continue
        scenario=s[r["scenario"]]
        for st in states(scenario,r):
            if name==BASE:
                a=same_state(chosen,scenario,d,p,st,policy_builder)
                count["exact_original_states"]+=1
                count["same_assignments"]+=int(a["identical_assignment"])
                strict=a["new_tie_cost"]<a["old_tie_cost"]
                require(strict== (not a["identical_assignment"]),"Refinement changed an equal fourth-cost plan")
                count["strict_improvements"]+=int(strict)
            else:
                same_state(BASE,scenario,d,p,st,policy_builder)
                count["candidate_own_states"]+=1
    return dict(count)


def main():
    parser=argparse.ArgumentParser();parser.add_argument("stage",choices=("development","confirmation","capacity_sensitivity","all"));args=parser.parse_args()
    dev,d,p=prepare();clinical=clinical_check()
    if args.stage=="development":
        r,s,v=audit("development",dev,d,p)
        timing=timings(r,s,d,p,r["methods"]);chosen=select(r,s,timing)
        save(OUT/"development_validation.json",dict(status="passed",**v,clinical=clinical));save(OUT/"development_timing.json",timing);save(OUT/"selection.json",chosen)
        print("Second development choice",chosen["chosen"],"qualified",chosen["qualified"],"directional",chosen["directional"],flush=True)
        for n,x in chosen["candidates"].items():print(n,x,flush=True)
        return
    selection=load(OUT/"selection.json");chosen=selection["chosen"]
    rd=load(OUT/"development.json");sd={x["id"]:x["scenario"] for x in rd["scenarios"]}
    require(select(rd,sd,load(OUT/"development_timing.json"))==selection,"Refinement selection differs from frozen evidence")
    for stage in ("confirmation","capacity_sensitivity") if args.stage=="all" else (args.stage,):
        r,s,v=audit(stage,load(COHORT)["profiles"],d,p);stats=analyze(r,s,chosen);proof=replay(r,s,d,p,chosen);timing=timings(r,s,d,p,(BASE,chosen))
        stats["acceptance"]["same_state_time_ratio"]=timing["summary"][chosen]["median_paired_time_ratio"]<=2
        save(OUT/f"{stage}_validation.json",dict(status="passed",clinical=clinical,**v,replay=proof));save(OUT/f"{stage}_statistics.json",stats);save(OUT/f"{stage}_timing.json",timing)
        print(stage,stats["acceptance"],proof,flush=True)


if __name__=="__main__":
    main()
