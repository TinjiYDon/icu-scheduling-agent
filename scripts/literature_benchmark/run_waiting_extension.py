"""Second development round and sealed independent waiting-model evaluation."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from evaluation import check_assignment, evaluate_trace, scenario_digest, score_at, simulate
from pressure_exact import PressureGuardedPolicy
from run_stability_benchmark import CONFIGS, HIGH, group, make_scenario, pressure_for, trajectory
from stability_model import priority_cutoff
from verify_experiment import close, direct_totals, require
from verify_tie_optimization import states
from run_waiting_optimization import (BASE, TIE, LITERATURE, DEV, TEST, OUT as FIRST_OUT, SPECS as FIRST_SPECS,
    MARGINS, MIN_WAIT_REDUCTION, sha, save, load, restore, add_metrics, summary, subset, analyze_pair, analyze,
    point_safeguards, sources as first_sources, waiting_trajectory as first_trajectory)


OUT=FIRST_OUT/"extension"
SPECS={**FIRST_SPECS,"development":((40,80),tuple(range(170101,170117)),"equal",FIRST_SPECS["development"][3])}
# horizon, age penalty, forecast, arrivals, max per-step loss, cumulative loss bp, stratified priority
RULES={
    "strict_h96":(48,.10,"trend",True,0,1500,False),
    "flex1_h48":(24,.15,"trend",True,1,1500,False),
    "strict_h96_lowage":(48,.025,"trend",True,0,1500,False),
    "flex1_budget25":(24,.10,"trend",True,1,2500,False),
    "strata_h96":(48,.10,"trend",True,0,1500,True),
    "strata_h96_lowage":(48,.025,"trend",True,0,1500,True),
}
AGE_GUARD=6
SEVERE_GUARD=2


def code_hashes():
    return {**first_sources(),**{name:sha(Path(__file__).with_name(name)) for name in (
        "run_waiting_extension.py","waiting_grouped_priority.py","verify_waiting_optimization.py")}}


def freeze():
    old=load(FIRST_OUT/"protocol.json")
    require(old["source_sha256"]==first_sources() and sha(TEST)==old["sealed_test_cohort_sha256"],"First-round source or sealed test data changed")
    choice=load(FIRST_OUT/"selection.json")
    require(not choice["qualified"] and all(x["safe"] for x in choice["candidates"].values()),"Extension trigger differs from first development")
    plan=dict(first_protocol_sha256=sha(FIRST_OUT/"protocol.json"),first_selection_sha256=sha(FIRST_OUT/"selection.json"),
        first_result_sha256=sha(FIRST_OUT/"development.json"),source_sha256=code_hashes(),development_cohort_sha256=sha(DEV),sealed_test_cohort_sha256=sha(TEST),
        rules={k:list(v) for k,v in RULES.items()},stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
        reason="All eight first-round alternatives passed point quality gates but none reduced high-load weighted waiting by 1%. Before any fifth-cohort simulation, add four mechanisms and retain the strict and bounded champions as anchors. New seed set for the fourth cohort. Reduce age weight, increase ordinary cumulative cap from 15 to 25 per 100 (still one score point per epoch and 12h cross-score guard), or allow exact same-current-score and same-initial-high-flag strata replacements while locking any reference severe admission waiting >=4h. Preserve all reference strata quotas, raw W, D and R; no higher-severity class loses a slot.",
        selection="Same original margins and 1% target on all-load and heavy; additionally ordinary p90 difference <=1h on both. Rank by smaller of two seed-half reductions; strict score (including stratified) preferred when within .025h of highest-ranked bounded choice at same qualification tier. Retain best original fixed-membership strict and best strict across all. If no practical qualifier choose safeguarded directional; if none choose safeguarded exploratory; record flags.",
        confirmation=old["confirmation"],margins=MARGINS,severe_guard_steps=SEVERE_GUARD,ordinary_age_guard_steps=AGE_GUARD,
        previous_tie_rule=TIE,diagnostic_literature_methods=list(LITERATURE))
    OUT.mkdir(parents=True,exist_ok=True); path=OUT/"protocol.json"
    if path.exists():require(load(path)==plan,"Extension protocol changed")
    else:save(path,plan)
    return old["design"],old["forecast"],plan


def records_for(pool,d,stage):
    beds,seeds,layout,levels=SPECS[stage]
    return [dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s)
            for b in beds for level in levels for seed in seeds
            for s in [make_scenario(pool,d,seed=seed,beds=b,level=level,layout=layout)]]


def methods_for(stage):
    if stage=="development":return (BASE,*RULES)
    if stage=="literature":return LITERATURE
    selected=load(OUT/"selection.json")
    return tuple(dict.fromkeys(n for n in (BASE,TIE,selected["chosen"],selected["best_strict"]) if n))


def policy_for(name,s,d):
    pressure=pressure_for(s,d)
    if name==BASE:return PressureGuardedPolicy(CONFIGS["budget_010"],pressure,"pressure_queue")
    _,_,_,_,limit,bp,strat=RULES[name]
    if strat:
        from waiting_grouped_priority import StratifiedWaitingPolicy
        return StratifiedWaitingPolicy(CONFIGS["budget_010"],pressure,"pressure_queue",severe_guard_steps=SEVERE_GUARD)
    from waiting_model import WaitingPolicy
    return WaitingPolicy(CONFIGS["budget_010"],pressure,"pressure_queue",loss_limit=limit,age_guard_steps=AGE_GUARD,loss_budget_bp=bp)


def fill(rows,s,d,forecast,name,prev,admitted,t,arrivals):
    for r in rows:
        p=r["pid"]; initial=s["patients"][p]["scores"][0]
        r["initial_score"]=initial;r["remaining_est_steps"]=d["forecast"][group(initial)][t-admitted[p] if p in prev else 0]
    arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
    if name not in RULES:return
    from waiting_forecast import apply_waiting_features
    h,age,variant,online,*_=RULES[name]
    apply_waiting_features(rows,prev,admitted,t,forecast,beds=len(s["zones"]),horizon=h,age_weight=age,variant=variant,
                           arrival_rate=mean(arrivals[-6:]) if online else 0.)


def extras(s,result):
    # Literature policies have no pressure certificate. Do not interpret a missing certificate as zero violations.
    if result["method"] in LITERATURE:
        temporary=dict(trace=[{**step,"guard":step.get("guard") or {}} for step in result["trace"]],metrics=result["metrics"])
        add_metrics(s,temporary)
        result["metrics"].update(severe_violations=None,reference_improvements=None)
    else:
        add_metrics(s,result)
    result["metrics"]["severe_replacements"]=sum((step.get("guard") or {}).get("severe_members_changed",0) for step in result["trace"]) if result["method"] not in LITERATURE else None
    return result


def run_trajectory(name,s,d,forecast):
    if name in LITERATURE:return extras(s,trajectory(s,name,d))
    if name==TIE:return extras(s,first_trajectory(name,s,d,forecast))
    policy=policy_for(name,s,d); admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter()
        fill(rows,s,d,forecast,name,prev,admitted,t,arrivals)
        assignment=policy(rows,zones,prev,M)
        elapsed=perf_counter()-start
        f=check_assignment(rows,zones,prev,M,assignment)
        changes=[p for p,b in prev.items() if assignment[p]!=b];moved.update(changes)
        high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(assignment)-set(prev)})
        audits.append(dict(guard=dict(policy.last_audit),solver_stats=dict(policy.last_stats),solver_seconds=elapsed,
                           priority_loss=priority_cutoff(rows,zones,prev)[3]-f[1]))
        return assignment

    result=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and result["metrics"]["fallback_count"]==0,"Solver fallback")
    for step,a in zip(result["trace"],audits):step.update(a)
    result["metrics"].update(repeat_moves=sum(max(0,n-1) for n in moved.values()),high_score_moves=high_moves,
          priority_loss_steps=sum(a["priority_loss"]>0 for a in audits),solver_mean_ms=1000*mean(a["solver_seconds"] for a in audits))
    return extras(s,dict(method=name,**result))


def job(payload):
    record,names,d,forecast=payload
    return record["id"],[dict(scenario=record["id"],**run_trajectory(n,record["scenario"],d,forecast)) for n in names]


def run_stage(d,forecast,stage,workers):
    pool=load(DEV if stage=="development" else TEST)["profiles"]
    records=records_for(pool,d,stage);names=methods_for(stage)
    manifest=dict(protocol_sha256=sha(OUT/"protocol.json"),selection_sha256=None if stage=="development" else sha(OUT/"selection.json"),
                  scenarios={r["id"]:r["sha256"] for r in records},methods=list(names),source_sha256=code_hashes())
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():
        require(load(target)["manifest"]==manifest,"Existing stage differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Checkpoint differs")
            for line in stream:
                if line.strip():
                    rec=json.loads(line);done[rec["id"]]=rec["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers) as executor:
        for future in as_completed([executor.submit(job,(r,names,d,forecast)) for r in records if r["id"] not in done]):
            sid,runs=future.result();done[sid]=runs
            stream.write(json.dumps(dict(id=sid,runs=runs),separators=(",",":"),allow_nan=False)+"\n");stream.flush()
            if len(done)%12==0 or len(done)==len(records):print(stage,len(done),"/",len(records),round(perf_counter()-start,1),"s",flush=True)
    runs=[r for rec in records for r in done[rec["id"]]]
    save(target,dict(stage=stage,methods=list(names),scenarios=records,runs=runs,summary=summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def choose(result,scenarios):
    heavy,hs=subset(result["runs"],scenarios,lambda s:s["level"] in ("high","surge"));whole=summary(result["runs"]);high=summary(heavy)
    seeds=sorted({s["seed"] for s in hs.values()});parts=[summary(subset(heavy,hs,lambda s:s["seed"] in part)[0]) for part in (set(seeds[:8]),set(seeds[8:]))]
    metric="weighted_wait_h_per_applicant";candidates={}
    for name in RULES:
        checks={label:{**point_safeguards(rows[name],rows[BASE]),"low_tail":rows[name]["low_p90_wait_h"]-rows[BASE]["low_p90_wait_h"]<=1.} for label,rows in (("overall",whole),("heavy",high))}
        safe=all(all(x.values()) for x in checks.values());drop=high[BASE][metric]-high[name][metric];halves=[x[BASE][metric]-x[name][metric] for x in parts]
        candidates[name]=dict(safe=safe,checks=checks,wait_drop=drop,reduction=drop/high[BASE][metric],half_drops=halves,
            qualified=safe and min(halves)>0 and drop>=MIN_WAIT_REDUCTION*high[BASE][metric],directional=safe and drop>0)

    def best(names):
        for field in ("qualified","directional","safe"):
            good=[n for n in names if candidates[n][field]]
            if good:return max(good,key=lambda n:(min(candidates[n]["half_drops"]),candidates[n]["wait_drop"],n))
        return None
    strict=best([n for n,v in RULES.items() if v[4]==0]);fixed=best([n for n,v in RULES.items() if v[4]==0 and not v[-1]])
    selected=best(list(RULES)) or max(RULES,key=lambda n:(candidates[n]["wait_drop"],n))
    if strict and candidates[strict]["qualified"]==candidates[selected]["qualified"] and candidates[strict]["wait_drop"]>=candidates[selected]["wait_drop"]-.025:selected=strict
    return dict(chosen=selected,best_strict=strict,best_fixed_strict=fixed,qualified=candidates[selected]["qualified"],candidates=candidates,overall=whole,heavy=high)


def audit(d,forecast,stage):
    result=load(OUT/f"{stage}.json");scenarios=restore(result); manifest=result["manifest"]
    require(manifest["source_sha256"]==code_hashes() and manifest["protocol_sha256"]==sha(OUT/"protocol.json"),"Frozen protocol differs")
    if stage!="development":require(manifest["selection_sha256"]==sha(OUT/"selection.json"),"Selection differs")
    expected={x["id"]:x["sha256"] for x in records_for(load(DEV if stage=="development" else TEST)["profiles"],d,stage)}
    require(expected==manifest["scenarios"]=={x["id"]:x["sha256"] for x in result["scenarios"]} and len(expected)==len(result["scenarios"]),"Scenario pairing differs")
    require(tuple(result["methods"])==methods_for(stage),"Method grid differs")
    counts=Counter(); paths=Counter();seen=set();sample_seeds=set(sorted({s["seed"] for s in scenarios.values()})[:2]);start=perf_counter()
    for r in result["runs"]:
        n,sid=r["method"],r["scenario"];s=scenarios[sid];m=r["metrics"]
        require((sid,n) not in seen,"Duplicate trajectory");seen.add((sid,n))
        require(len({p["profile_id"] for p in s["patients"].values()})==len(s["patients"]),"Duplicate profile")
        totals=evaluate_trace(s,r["trace"],s["move_budget"],HIGH)
        for k,v in totals.items():
            if isinstance(v,(int,float)) or v is None:close(v,m[k])
        direct_totals(s,r["trace"],m,HIGH)
        recomputed=extras(s,dict(method=n,trace=r["trace"],metrics={}))["metrics"]
        for k,v in recomputed.items():close(v,m[k])
        require(m["fallback_count"]==0,"Solver failure");counts["trajectories"]+=1;counts["decisions"]+=len(r["trace"])
        if n in LITERATURE:continue
        pressure=pressure_for(s,d);arrivals=[];low_total=loss_total=0
        for t,rows,prev,admitted,hist,occupied,regret,step in states(s,r):
            fill(rows,s,d,forecast,n,prev,admitted,t,arrivals)
            f=check_assignment(rows,s["zones"],prev,s["move_budget"],step["assignment"]);a=step["guard"]
            require(f==step["f"] and priority_cutoff(rows,s["zones"],prev)[3]-f[1]==step["priority_loss"],"Physical objective differs")
            baseline=PressureGuardedPolicy(CONFIGS["budget_010"],pressure,"pressure_queue");baseline.total_occupied=occupied;baseline.total_regret=regret
            ref=baseline(rows,s["zones"],prev,s["move_budget"]);rf=check_assignment(rows,s["zones"],prev,s["move_budget"],ref);counts["same_state_references"]+=1
            if n not in RULES:
                require(a==baseline.last_audit and f[1]==rf[1],"Base/tie guard differs");continue
            for k in ("priority_optimum","locked_mismatch","minimum_mismatch","mismatch_upper","allowance","pressure_protected","cumulative_limit","cumulative_occupied"):
                require(a[k]==baseline.last_audit[k],"Reference guard mismatch: "+k)
            require(f[5]<=rf[5]==a["ref_moves"] and f[4]<=rf[4]==a["ref_mismatch"],"Moves/mismatch exceeds baseline")
            rr={x["pid"]:x for x in rows};pending=set(rr)-set(prev);severe={p for p in pending if max(rr[p]["score"],rr[p]["initial_score"])>=HIGH}
            selected=set(step["assignment"])-set(prev);ref_new=set(ref)-set(prev);low=pending-severe;count=len(ref_new&low);low_total+=count
            loss=(rf[1]-f[1])//100;strat=RULES[n][-1];limit,bp=RULES[n][4:6]
            if strat:
                def strata(ps):return Counter(f"{rr[p]['score']}:{int(rr[p]['initial_score']>=HIGH)}" for p in ps)
                require(strata(selected)==strata(ref_new)==a["strata_selected"]==a["strata_ref"] and loss==0,"Priority strata changed")
                locked={p for p in ref_new&severe if rr[p]["wait_steps"]>=SEVERE_GUARD}
                require(locked<=selected and set(a["protected_severe"])==locked,"Aged severe applicant withdrawn")
                require(a["severe_members_changed"]==len((selected&severe)-(ref_new&severe)),"Severe replacements differ")
                counts["severe_replacements"]+=a["severe_members_changed"]
            else:
                require(selected&severe==ref_new&severe and a["severe_equal"],"Severe admission identity changed")
                clear=all(rr[p]["score"]<HIGH for p in pending-ref_new)
                cap=min(limit,count,low_total*bp//10000-loss_total) if clear else 0
                require(rf[1]-f[1]==loss*100 and 0<=loss<=cap==a["loss_cap"],"Priority loss cap exceeded")
                if count:
                    cutoff=min(rr[p]["score"] for p in ref_new&low)
                    require(all(rr[p]["score"]>=cutoff-1 for p in selected&low),"Low score cutoff exceeded")
                lowest=min((rr[p]["score"] for p in selected),default=13)
                require(not any(rr[p]["wait_steps"]>=AGE_GUARD and rr[p]["score"]>lowest for p in low-selected),"Ordinary aged priority bypassed")
            loss_total+=loss
            require(a["total_low_admitted"]==low_total and a["total_score_loss"]==loss_total and len(selected&low)==count,"Cumulative loss/count differs")
            before=sum(rr[p]["waiting_cost"] for p in ref_new);after=sum(rr[p]["waiting_cost"] for p in selected)
            require(after<=before==a["ref_waiting_cost"] and after==a["waiting_cost"] and (after==before)==(step["assignment"]==ref),"Waiting objective/reference tie differs")
            H=sum(rr[p]["remaining_est_steps"]*(100+pressure[s["zones"][b]]) for p,b in step["assignment"].items() if rr[p]["zone"]!=s["zones"][b])
            delta=max(0,f[4]-baseline.last_audit["minimum_mismatch"])
            require(H==a["forecast_cost"] and delta==a["regret"] and regret+delta==a["cumulative_regret"]<=a["cumulative_limit"],"Matching exposure/credit differs")
            counts["candidate_decisions"]+=1;counts["waiting_improvements"]+=int(after<before);counts["score_loss_decisions"]+=int(loss>0);paths[step["solver_stats"]["path"]]+=1
            if t in (8,25,45,59) and s["seed"] in sample_seeds:
                p=policy_for(n,s,d);p.total_occupied=occupied;p.total_regret=regret;p.total_low_admitted=low_total-count;p.total_score_loss=loss_total-loss
                require(p(rows,s["zones"],prev,s["move_budget"])==step["assignment"] and p.last_audit==a,"Deterministic decision replay differs");counts["replays"]+=1
        if n in RULES:require(loss_total==m["priority_loss_score"] and low_total==m["low_admissions"],"Aggregate score loss/low admissions differ")
    require(seen=={(sid,n) for sid in scenarios for n in result["methods"]},"Missing paired runs")
    for n,row in summary(result["runs"]).items():
        for k,v in row.items():close(v,result["summary"][n][k])
    validation=dict(status="passed",scenarios=len(scenarios),**counts,solver_paths=dict(paths),audit_seconds=perf_counter()-start)
    save(OUT/f"{stage}_validation.json",validation);print(stage,validation,flush=True)
    return result,scenarios


def main():
    parser=argparse.ArgumentParser();parser.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","literature","verify"));parser.add_argument("--workers",type=int,default=4);args=parser.parse_args()
    d,f,_=freeze()
    if args.stage=="select":
        r,s=audit(d,f,"development");selected=choose(r,s);save(OUT/"selection.json",selected)
        print("Selected",selected["chosen"],"qualified",selected["qualified"],flush=True)
        for n,x in selected["candidates"].items():print(n,round(x["wait_drop"],5),round(x["reduction"]*100,3),x["safe"],x["half_drops"],flush=True)
    elif args.stage=="verify":
        chosen=load(OUT/"selection.json")["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s=audit(d,f,stage);stat=analyze(r,s,chosen)
            for key,comparisons in (("overall",stat["overall_comparisons"]),("heavy",stat["heavy_comparisons"])):
                stat["acceptance"][key]["low_tail"]=comparisons[BASE]["low_p90_wait_h"]["upper_95"]<=1.
            save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
        if (OUT/"literature.json").exists():
            r,s=audit(d,f,"literature");formal=load(OUT/"confirmation.json");runs=r["runs"]+[x for x in formal["runs"] if x["scenario"] in s]
            ids={x["id"]:x["sha256"] for x in formal["scenarios"]};require(all(ids[x["id"]]==x["sha256"] for x in r["scenarios"]),"Literature pairing differs")
            save(OUT/"literature_statistics.json",dict(summary=summary(runs),comparisons={n:analyze_pair(runs,s,chosen,n) for n in LITERATURE}))
    else:run_stage(d,f,args.stage,args.workers)


if __name__=="__main__":main()
