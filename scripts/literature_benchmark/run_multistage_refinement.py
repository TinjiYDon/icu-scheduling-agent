"""Forecast/search refinement; sixth development, sealed seventh confirmation."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

import run_multistage as old
from evaluation import check_assignment, scenario_digest, score_at, simulate
from multistage_forecast_v2 import load_training_forecast_v2
from multistage_policy import visible_features
from multistage_policy_v2 import RefinedPolicy, RefinementConfig
from run_stability_benchmark import HIGH, LOADS, make_scenario, prepare, pressure_for
from run_waiting_optimization import (BASE,MARGINS,analyze_pair,interval_safeguards,point_safeguards,
                                      load,restore,save,sha,subset,summary)
from stability_model import priority_cutoff
from verify_experiment import require


OUT=old.OUT.parent/"icu_multistage_refinement"
DEV=old.TEST
TEST=OUT/"clinical_cohort.json"
OLD="roll_moves_h3"
PRIOR_WAIT=old.PRIOR_WAIT
RULES={
    "forecast_v2_only":RefinementConfig(),
    "wide_v2":RefinementConfig(3,4,0,4,"moves",True,False,True),
    "confirmed_strict":RefinementConfig(3,4,6,4,"moves",True,False,True),
    "confirmed_flex":RefinementConfig(3,4,6,3,"balanced",True,True,True),
}
SPECS={
    "development":((40,80),tuple(range(220101,220109)),"equal",tuple(LOADS)),
    "confirmation":((40,80),tuple(range(230101,230125)),"equal",tuple(LOADS)),
    "capacity_sensitivity":((80,),tuple(range(240101,240109)),"proportional",("high","surge")),
}
WAIT_TARGET=.01
MOVE_TARGET=.02
MODEL=None


def source_hashes():
    names=("multistage_policy_v2.py","multistage_forecast_v2.py","run_multistage_refinement.py","multistage_rollout_diagnostic.py")
    return {**old.code_hashes(),**{n:sha(Path(__file__).with_name(n)) for n in names}}


def freeze():
    _,_,d=prepare();forecast=load_training_forecast_v2();OUT.mkdir(exist_ok=True,parents=True)
    plan=dict(old_protocol_sha256=sha(old.OUT/"experiment_protocol.json"),old_confirmation_sha256=sha(old.OUT/"confirmation_statistics.json"),
      development_cohort_sha256=sha(DEV),sealed_heldout_sha256=sha(TEST),source_sha256=source_hashes(),design=d,training=forecast.training,
      prior_forecast_sha256=sha(old.DEV.parent/"protocol.json"),
      rollout_diagnostic_sha256=sha(OUT/"rollout_diagnosis.json"),forecast_diagnostic_sha256=sha(OUT/"forecast_diagnostics.json"),
      rules={n:asdict(cfg) for n,cfg in RULES.items()},stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
      forecast="Condition on observed arrival counts with known synthetic design four load tiers and early surge shape, no actual current level/count or future events. Empirical donor conditional release and stratified scenario draws, first four pools only. No score prediction improvement assumption. Prior forecasts kept for historical controls.",
      search="Forecast-only changes only scenario model/sampling. Wide version expands variants, ranks by early conditional release, clips horizon at known end of evaluation. Confirmed versions select on planning draws then check the single proposed candidate on six fresh draws, reject to anchor on failure. Strict reference frontier and exact W retained. Flex variant protects reference current-or-initial >=4 admission membership, uses prior flex anchor and continuation with exact bounded ordinary loss <=1 per period, 25/100 cumulative and 12h age protection; additional release candidate. Flexible candidate R,D <= strict reference; strict front points may spend less budget with more transfers. All actual constraints audited.",
      selection="Sixth 8 new seed clusters, 40/80 ×4 loads. All and high+surge quality point margins, including initial ordinary P90 <=+1h, no failures. For strict zero score loss; flex bounded ordinary audited. Joint practical heavy improvements ≥1% weighted wait and ≥2% move, each direction nonnegative in both seed halves. Rank qualifying by min normalized gain then sum; otherwise two directional gains then safe one-direction, rank by sum normalized. Keep strongest strict and flex separately if different. No seventh outcomes before frozen selection.",
      confirmation="Seventh independent patients 24 new seeds × all loads × 2 scales (192); additional 16 proportional heavy cases. Old exact, old multistage, prior bounded waiting, forecast-only, selected and best strict if distinct. All metrics recomputed, 50k paired seed bootstrap. Primary heavy weighted wait/move both upper<0 plus practical targets; full/high-load quality gates. Preserve earlier evidence; report controlled flex differently from strict.",margins=MARGINS,targets=dict(wait=WAIT_TARGET,move=MOVE_TARGET))
    path=OUT/"protocol.json"
    if path.exists():require(load(path)==json.loads(json.dumps(plan)),"Refinement protocol changed")
    else:save(path,plan)
    return d,forecast,plan


def init_worker():
    global MODEL
    old.init_worker();MODEL=load_training_forecast_v2()


def records_for(pool,d,stage):
    beds,seeds,layout,levels=SPECS[stage]
    return [dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s)
            for b in beds for level in levels for seed in seeds
            for s in [make_scenario(pool,d,seed=seed,beds=b,level=level,layout=layout)]]


def methods_for(stage):
    if stage=="development":return (BASE,OLD,PRIOR_WAIT,*RULES)
    c=load(OUT/"selection.json")
    return tuple(dict.fromkeys(n for n in (BASE,OLD,PRIOR_WAIT,"forecast_v2_only",c["chosen"],c["best_strict"]) if n))


def run_trajectory(name,s,d,model=None):
    if name not in RULES:return old.run_trajectory(name,s,d)
    model=model or MODEL;cfg=RULES[name]
    prior_forecast=old.WAIT_FORECAST or load(old.DEV.parent/"protocol.json")["forecast"]
    policy=RefinedPolicy(cfg,pressure_for(s,d),d,model,prior_forecast,s["seed"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t)
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        assignment=policy.decide(rows,zones,prev,M,admitted,t,arrivals)
        f=check_assignment(rows,zones,prev,M,assignment);guard=dict(policy.last_audit);stats=dict(policy.last_stats)
        loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*guard["raw_loss_score"] and (loss==0 or cfg.flexible),"Refinement priority audit differs")
        changes=[p for p,b in prev.items() if assignment[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(assignment)-set(prev)})
        audits.append(dict(guard=guard,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return assignment

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Refinement solver failure")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=old.enrich(s,dict(method=name,**r))
    for key in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][key+"_steps"]=sum(a["solver_stats"][key] for a in audits)
    return r


def one_job(payload):
    rec,names,d=payload
    return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def run_stage(d,stage,workers):
    if stage!="development":
        verified=load(OUT/"development_validation.json")
        require(verified["status"]=="passed" and verified["result_sha256"]==sha(OUT/"development.json")
                and verified["protocol_sha256"]==sha(OUT/"protocol.json")
                and verified["selection_recomputed"]==load(OUT/"selection.json"),"Development selection not independently verified")
    names=methods_for(stage);items=records_for(load(DEV if stage=="development" else TEST)["profiles"],d,stage)
    manifest=dict(protocol_sha256=sha(OUT/"protocol.json"),source_sha256=source_hashes(),selection_sha256=None if stage=="development" else sha(OUT/"selection.json"),
                  methods=list(names),scenarios={r["id"]:r["sha256"] for r in items})
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(load(target)["manifest"]==manifest,"Existing stage differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Refinement checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as executor:
        for f in as_completed([executor.submit(one_job,(rec,names,d)) for rec in items if rec["id"] not in done]):
            sid,runs=f.result();done[sid]=runs;stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[r for rec in items for r in done[rec["id"]]];old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,summary=summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def select(result,scenarios):
    heavy,hs=subset(result["runs"],scenarios,lambda s:s["level"] in ("high","surge"));whole=summary(result["runs"]);hm=summary(heavy)
    seeds=sorted({s["seed"] for s in hs.values()});parts=[summary(subset(heavy,hs,lambda s:s["seed"] in p)[0]) for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    def gains(a,b):return 1-a["weighted_wait_h_per_applicant"]/b["weighted_wait_h_per_applicant"],1-a["moves_per_100_patient_days"]/b["moves_per_100_patient_days"]
    candidates={}
    for n,cfg in RULES.items():
        checks={label:{**point_safeguards(t[n],t[BASE]),"low_tail":t[n]["low_p90_wait_h"]-t[BASE]["low_p90_wait_h"]<=1} for label,t in (("overall",whole),("heavy",hm))}
        safe=all(all(x.values()) for x in checks.values()) and (cfg.flexible or whole[n]["priority_loss_steps"]==0)
        w,m=gains(hm[n],hm[BASE]);halves=[gains(x[n],x[BASE]) for x in parts]
        candidates[n]=dict(safe=safe,checks=checks,wait_reduction=w,move_reduction=m,half_gains=halves,
            qualified=safe and w>=WAIT_TARGET and m>=MOVE_TARGET and all(i>=0 and j>=0 for i,j in halves),
            joint_direction=safe and w>0 and m>0,directional=safe and (w>0 or m>0),
            minimum=min(w/WAIT_TARGET,m/MOVE_TARGET),total=w/WAIT_TARGET+m/MOVE_TARGET)
    def best(names):
        for status in ("qualified","joint_direction","directional","safe"):
            good=[n for n in names if candidates[n][status]]
            if good:return max(good,key=lambda n:((candidates[n]["minimum"],candidates[n]["total"]) if status=="qualified" else (candidates[n]["total"],candidates[n]["minimum"]),n))
        return None
    chosen=best(list(RULES)) or max(RULES,key=lambda n:candidates[n]["total"])
    strict=best([n for n,c in RULES.items() if not c.flexible])
    return dict(chosen=chosen,best_strict=strict,qualified=candidates[chosen]["qualified"],candidates=candidates,overall=whole,heavy=hm)


def analyze(result,scenarios,chosen):
    stat=old.analyze_stage(result,scenarios,chosen)
    for label,key in (("quality_overall","overall_comparisons"),("quality_heavy","heavy_comparisons")):
        stat["acceptance"][label]["low_tail"]=stat[key][BASE]["low_p90_wait_h"]["upper_95"]<=1
    return stat


def main():
    parser=argparse.ArgumentParser();parser.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));parser.add_argument("--workers",type=int,default=6);args=parser.parse_args()
    d,_,_=freeze()
    if args.stage=="select":
        from verify_multistage_refinement import audit_stage
        r,s=audit_stage("development",d);c=select(r,s);save(OUT/"selection.json",c)
        print("Refinement selection",c["chosen"],"strict",c["best_strict"],"joint",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,v,flush=True)
    elif args.stage=="verify":
        from verify_multistage_refinement import audit_stage
        c=load(OUT/"selection.json")["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s=audit_stage(stage,d);stat=analyze(r,s,c);save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,args.stage,args.workers)


if __name__=="__main__":main()
