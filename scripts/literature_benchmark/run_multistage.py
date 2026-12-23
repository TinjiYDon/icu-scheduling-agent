"""Development, sealed sixth-cohort confirmation and literature-adapter comparison."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from evaluation import check_assignment, evaluate_trace, scenario_digest, score_at, simulate
from multistage_forecast import development_validation, load_training_forecast, sample_paths
from multistage_policy import MultistagePolicy, RolloutConfig, visible_features
from pressure_exact import PressureGuardedPolicy
from run_stability_benchmark import CONFIGS, HIGH, LOADS, make_scenario, prepare as original_design, pressure_for
from run_waiting_optimization import (BASE, MARGINS, add_metrics, analyze_pair, point_safeguards, restore,
                                       sha, summary, subset, load, save)
from stability_model import priority_cutoff
from verify_experiment import close, direct_totals, require
from verify_tie_optimization import states


ROOT=Path(__file__).resolve().parents[3]/"output"
OUT=ROOT/"icu_multistage_research"
DEV=ROOT/"icu_waiting_optimization"/"clinical_cohort.json"
TEST=OUT/"clinical_cohort.json"
PRIOR_WAIT="flex1_budget25"
RULES={
    "roll_wait_h3": RolloutConfig(3,4,2,"wait"),
    "roll_moves_h3": RolloutConfig(3,4,2,"moves"),
    "roll_balanced_h5": RolloutConfig(5,5,3,"balanced"),
}
SPECS={
    "development":((40,80),tuple(range(180101,180113)),"equal",tuple(LOADS)),
    "confirmation":((40,80),tuple(range(190101,190125)),"equal",tuple(LOADS)),
    "capacity_sensitivity":((80,),tuple(range(200101,200109)),"proportional",("high","surge")),
    "literature_development":((40,80),tuple(range(210101,210103)),"equal",("high","surge")),
    "literature":((40,80),tuple(range(190101,190109)),"equal",("high","surge")),
}
LITERATURE_CONFIGS={
    "vanc12":dict(mode="vanc",horizon=2,samples=1,move_cost=12),
    "vanc36":dict(mode="vanc",horizon=2,samples=1,move_cost=36),
    "hifo1":dict(mode="hifo",horizon=2,samples=2,move_cost=1),
    "hifo3":dict(mode="hifo",horizon=2,samples=2,move_cost=3),
}
WAIT_TARGET=.01
MOVE_TARGET=.02
MODEL=None
WAIT_FORECAST=None


def code_hashes():
    names=("multistage_policy.py","multistage_frontier.py","multistage_forecast.py","run_multistage.py",
           "pressure_exact.py","stability_model.py","pressure_model.py","evaluation.py","exact.py",
           "run_stability_benchmark.py","run_waiting_extension.py","run_waiting_optimization.py","waiting_model.py","waiting_forecast.py")
    return {n:sha(Path(__file__).with_name(n)) for n in names}


def freeze():
    _,_,design=original_design();model=load_training_forecast()
    plan=dict(design=design,training=model.training,development_cohort_sha256=sha(DEV),sealed_heldout_sha256=sha(TEST),
        methods={n:asdict(c) for n,c in RULES.items()},stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
        margins=MARGINS,wait_reduction_target=WAIT_TARGET,move_reduction_target=MOVE_TARGET,source_sha256=code_hashes(),
        objective="Statewise strict current score; cumulative local mismatch loss 1%, zero when queue, efficient (D,R) frontier. Finite horizon stochastic rollout with base pressure policy as fixed observation-adaptive recourse. Candidate sample paths common, future realized service/arrivals not passed. Candidate only considered when forecast queue value (weighted waiting plus one terminal-period queue cost), moves, both high group waits and new admissions no worse and projected mismatch rate <= reference+0.25pp. Optimize frozen order; preserve reference on equality. Finite rollout is approximate, exact front point certificates and audited current budgets.",
        selection="Development fifth cohort only, 12 seeds × 40/80 × 4 loads. Both all-load and high+surge point safeguards MARGINS + zero raw priority loss. Joint practical targets: weighted wait reduction>=1% and move reduction>=2% in high+surge, both directions positive in both seed halves. Among joint qualifiers choose maximized minimum normalized gain. Otherwise safest directional maximize balanced sum of normalized gains (any wait or moves positive, other non-worse within margins), then whole movement/queue. Mark if joint target not met; no fifth in training, no sixth outcomes before selection.",
        confirmation="Sixth clinical pool 24 new event seeds ×40/80×4 levels; paired seed-cluster 50k bootstrap. Primary high+surge wait and movement differences; report each one-sided upper<0, practical targets and overall/heavy quality noninferiority. 16 proportional 80-bed sensitivity scenarios. Include prior finite ordinary priority waiting variant, same-frontier ablation with only ref R,D and deterministic one-world rollout. No resubstitution of sixth in predictor or selection.",
        literature_plan="Separate version/source freeze before outcomes. Vanc anticipatory deterministic planned-path ILP and HIFO-inspired stochastic root-shared two-stage model (future scenario plans), shared ICU feasible current domain, no proposed matching budget. Calibrate on 8 prelisted fifth-pool scenarios, two move cost settings each. Jointly compare selected adapters with frozen multistage on 32 prelisted independent high/surge scenes; use paired identical patient/arrival/service inputs. Scope adaptation, no claim full paper reproduction.")
    path=OUT/"experiment_protocol.json"
    if path.exists(): require(load(path)==json.loads(json.dumps(plan)),"Multistage protocol changed")
    else:save(path,plan)
    return design,model,plan


def init_worker():
    global MODEL,WAIT_FORECAST
    MODEL=load_training_forecast()
    WAIT_FORECAST=load(DEV.parent/"protocol.json")["forecast"]


def records_for(pool,d,stage):
    b,seeds,layout,levels=SPECS[stage]
    return [dict(id=f"{layout}-{beds}-{level}-{seed}",sha256=scenario_digest(s),scenario=s)
            for beds in b for level in levels for seed in seeds
            for s in [make_scenario(pool,d,seed=seed,beds=beds,level=level,layout=layout)]]


def chosen_config(name):
    if name in RULES:return RULES[name]
    chosen=RULES[load(OUT/"selection.json")["chosen"]]
    if name=="same_point_lookahead":return RolloutConfig(**{**asdict(chosen),"full_frontier":False})
    if name=="one_world_lookahead":return RolloutConfig(**{**asdict(chosen),"samples":1})
    raise ValueError(name)


def methods_for(stage):
    if stage=="development":return (BASE,*RULES)
    if stage=="literature_development":return tuple(LITERATURE_CONFIGS)
    if stage=="literature":return tuple(load(OUT/"literature_selection.json")["chosen"].values())
    picked=load(OUT/"selection.json")["chosen"]
    return (BASE,picked,"same_point_lookahead","one_world_lookahead",PRIOR_WAIT)


def enrich(s,r):
    t=[{**step,"guard":step.get("guard") or {}} for step in r["trace"]]
    add_metrics(s,dict(trace=t,metrics=r["metrics"]))
    m=r["metrics"]
    if r["method"] in LITERATURE_CONFIGS:
        m.update(severe_violations=None,reference_improvements=None)
    for metric in ("changed","budget_changed","forecast_evaluated","fallback","optimal","feasible"):
        m[metric+"_steps"]=sum(bool(step.get("solver_stats",{}).get(metric)) for step in r["trace"])
    return r


def run_trajectory(name,s,d,model=None):
    model=model or MODEL
    if name==PRIOR_WAIT:
        from run_waiting_extension import run_trajectory as prior_trajectory
        return enrich(s,prior_trajectory(name,s,d,WAIT_FORECAST or load(DEV.parent/"protocol.json")["forecast"]))
    pressure=pressure_for(s,d)
    if name==BASE:policy=PressureGuardedPolicy(CONFIGS["budget_010"],pressure,"pressure_queue")
    elif name in LITERATURE_CONFIGS:policy=PressureGuardedPolicy(CONFIGS["budget_010"],pressure,"pressure_queue")
    else:policy=MultistagePolicy(chosen_config(name),pressure,d,model,s["seed"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t)
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        if name==BASE:
            assignment=policy(rows,zones,prev,M);guard=dict(policy.last_audit); stats=dict(policy.last_stats)
        elif name in LITERATURE_CONFIGS:
            from multistage_literature import solve_anticipatory
            cfg=LITERATURE_CONFIGS[name]
            seed=(s["seed"]*1000003+t*9176+479)%2**32
            paths=sample_paths(rows,prev,admitted,t,arrivals,cfg["horizon"],cfg["samples"],seed,model,beds=len(zones))
            assignment,stats=solve_anticipatory(rows,zones,prev,M,paths,tick=t,admitted=admitted,
                                                move_cost=cfg["move_cost"],mode=cfg["mode"],time_limit=.20)
            guard=None
        else:
            assignment=policy.decide(rows,zones,prev,M,admitted,t,arrivals);guard=dict(policy.last_audit);stats=dict(policy.last_stats)
        f=check_assignment(rows,zones,prev,M,assignment)
        loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==0,"Strict current admission weight violated")
        changes=[p for p,b in prev.items() if assignment[p]!=b];moved.update(changes)
        high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(assignment)-set(prev)})
        audits.append(dict(guard=guard,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return assignment

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Unresolved trajectory")
    for step,record in zip(r["trace"],audits):step.update(record)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                         priority_loss_steps=sum(x["priority_loss"]>0 for x in audits))
    return enrich(s,dict(method=name,**r))


def one_job(payload):
    record,names,d=payload
    return record["id"],[dict(scenario=record["id"],**run_trajectory(n,record["scenario"],d)) for n in names]


def compact_save(path,value):
    tmp=path.with_suffix(".tmp")
    with tmp.open("w",encoding="utf-8") as out:json.dump(value,out,ensure_ascii=False,separators=(",",":"),allow_nan=False)
    tmp.replace(path)


def literature_freeze():
    path=OUT/"literature_protocol.json"
    plan=dict(primary_protocol_sha256=sha(OUT/"experiment_protocol.json"),source_sha256=sha(Path(__file__).with_name("multistage_literature.py")),
               configurations=LITERATURE_CONFIGS,selection="Within each published-method adaptation select move-cost setting on 8 fixed development scenes, prefer point match/admission and high wait safeguards against original strict solver, then lowest 2*weighted_wait + moves_per_100_patient_days/(10) + 100*(1-matching_rate) as a fixed illustrative ranking. Record solver optimal/feasible/fallback. No independent test outcomes used.",
               time_limit_seconds=.20,scope="Vanc deterministic anticipatory time-indexed planning and HIFO-inspired two-stage stochastic time-indexed flow planning with common root, scenario-specific future paths. No full original HIFO affine robust or weekly planning; common current hard constraints applied. Future samples are model draws, not observed actual future. Vanc's prior calibrated move cost included. HIFO scale adaptation cost research choice. Time-limited solutions may be feasible, with fallback logged.")
    if path.exists():require(load(path)==plan,"Literature plan changed")
    else:save(path,plan)
    return plan


def run_stage(d,stage,workers):
    literature=stage.startswith("literature")
    if literature:literature_freeze()
    is_dev=stage in ("development","literature_development")
    pool=load(DEV if is_dev else TEST)["profiles"]
    records=records_for(pool,d,stage);names=methods_for(stage)
    manifest=dict(protocol_sha256=sha(OUT/"experiment_protocol.json"),source_sha256=code_hashes(),
              selection_sha256=None if is_dev else sha(OUT/"selection.json"),methods=list(names),
              literature_protocol_sha256=sha(OUT/"literature_protocol.json") if literature else None,
              literature_selection_sha256=sha(OUT/"literature_selection.json") if stage=="literature" else None,
              scenarios={r["id"]:r["sha256"] for r in records})
    path=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if path.exists():require(load(path)["manifest"]==manifest,"Existing stage mismatch");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Incompatible checkpoint")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    jobs=[(r,names,d) for r in records if r["id"] not in done]
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as executor:
        for f in as_completed([executor.submit(one_job,j) for j in jobs]):
            sid,runs=f.result();done[sid]=runs
            stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,separators=(",",":"),allow_nan=False)+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(records):print(stage,len(done),"/",len(records),round(perf_counter()-start,1),"s",flush=True)
    runs=[r for rec in records for r in done[rec["id"]]]
    compact_save(path,dict(stage=stage,methods=list(names),scenarios=records,runs=runs,summary=summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def selection_point(result,scenarios):
    heavy,hs=subset(result["runs"],scenarios,lambda s:s["level"] in ("high","surge"));overall=summary(result["runs"]);h=summary(heavy)
    seeds=sorted({s["seed"] for s in hs.values()}); halves=[set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:])]
    parts=[summary(subset(heavy,hs,lambda s:s["seed"] in part)[0]) for part in halves]
    def gains(a,b):return (1-a["weighted_wait_h_per_applicant"]/b["weighted_wait_h_per_applicant"],1-a["moves_per_100_patient_days"]/b["moves_per_100_patient_days"])
    candidates={}
    for name in RULES:
        checks={"overall":point_safeguards(overall[name],overall[BASE]),"heavy":point_safeguards(h[name],h[BASE])}
        safe=all(all(v.values()) for v in checks.values()) and overall[name]["priority_loss_steps"]==0
        wait,move=gains(h[name],h[BASE]);halfg=[gains(p[name],p[BASE]) for p in parts]
        candidates[name]=dict(safe=safe,checks=checks,wait_reduction=wait,move_reduction=move,half_gains=halfg,
            qualified=safe and wait>=WAIT_TARGET and move>=MOVE_TARGET and all(a>0 and b>0 for a,b in halfg),
            directional=safe and (wait>0 or move>0),balanced_score=wait/WAIT_TARGET+move/MOVE_TARGET)
    good=[n for n,v in candidates.items() if v["qualified"]]
    directional=[n for n,v in candidates.items() if v["directional"]]
    safe=[n for n,v in candidates.items() if v["safe"]]
    picked=max(good,key=lambda n:(min(candidates[n]["wait_reduction"]/WAIT_TARGET,candidates[n]["move_reduction"]/MOVE_TARGET),n)) if good else max(directional or safe or list(RULES),key=lambda n:(candidates[n]["balanced_score"],n))
    return dict(chosen=picked,qualified=bool(good),candidates=candidates,overall=overall,heavy=h)


def select_literature(d):
    r=load(OUT/"literature_development.json");scenarios=restore(r)
    baseline=[dict(scenario=sid,**run_trajectory(BASE,s,d,None)) for sid,s in scenarios.items()]
    summaries=summary(r["runs"]+baseline);chosen={};evaluation={}
    for label,options in (("vanc",("vanc12","vanc36")),("hifo",("hifo1","hifo3"))):
        candidates={}
        for name in options:
            row=summaries[name];base=summaries[BASE]
            safe=row["matching_rate"]-base["matching_rate"]>=MARGINS["matching"] and row["admission_rate"]-base["admission_rate"]>=MARGINS["admission"] and row["high_mean_wait_h"]-base["high_mean_wait_h"]<=MARGINS["high_wait"]
            cost=2*row["weighted_wait_h_per_applicant"]+row["moves_per_100_patient_days"]/10+100*(1-row["matching_rate"])
            candidates[name]=dict(safe=safe,ranking_cost=cost)
        chosen[label]=min(options,key=lambda n:(not candidates[n]["safe"],candidates[n]["ranking_cost"],n));evaluation[label]=candidates
    save(OUT/"literature_selection.json",dict(chosen=chosen,point_checks=evaluation,summary=summaries))
    print("Literature selection",chosen,flush=True)


def verify(stage,d):
    from verify_multistage import audit_stage
    return audit_stage(stage,d)


def analyze_stage(result,scenarios,chosen):
    r=summary(result["runs"]);heavy,hs=subset(result["runs"],scenarios,lambda s:s["level"] in ("high","surge"))
    names=result["methods"]
    overall={n:analyze_pair(result["runs"],scenarios,chosen,n) for n in names if n!=chosen}
    hc={n:analyze_pair(heavy,hs,chosen,n) for n in names if n!=chosen}
    from run_waiting_optimization import interval_safeguards
    w=hc[BASE]["weighted_wait_h_per_applicant"];m=hc[BASE]["moves_per_100_patient_days"]
    accept=dict(waiting_reduction=w["upper_95"]<0,move_reduction=m["upper_95"]<0,
                practical_wait=-w["difference"]>=WAIT_TARGET*w["reference_mean"],practical_moves=-m["difference"]>=MOVE_TARGET*m["reference_mean"],
                quality_overall=interval_safeguards(overall[BASE]),quality_heavy=interval_safeguards(hc[BASE]))
    per_load={}
    for level in sorted({s["level"] for s in scenarios.values()}):
        rr,ss=subset(result["runs"],scenarios,lambda s:s["level"]==level)
        per_load[level]=dict(summary=summary(rr),against_base=analyze_pair(rr,ss,chosen,BASE))
    return dict(chosen=chosen,overall=r,heavy=summary(heavy),overall_comparisons=overall,heavy_comparisons=hc,
                acceptance=accept,by_load=per_load,seed_clusters=len({s["seed"] for s in scenarios.values()}),bootstrap_draws=50000)


def main():
    parser=argparse.ArgumentParser();parser.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","literature_development","literature_select","literature","verify"));parser.add_argument("--workers",type=int,default=4);args=parser.parse_args()
    d,model,_=freeze()
    if args.stage=="select":
        result,scenarios=verify("development",d);c=selection_point(result,scenarios);save(OUT/"selection.json",c)
        print("Selected",c["chosen"],"joint target",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,v,flush=True)
        save(OUT/"forecast_development_validation.json",development_validation(model))
    elif args.stage=="literature_select":
        verify("literature_development",d);select_literature(d)
    elif args.stage=="verify":
        chosen=load(OUT/"selection.json")["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s=verify(stage,d);stat=analyze_stage(r,s,chosen);save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
        if (OUT/"literature.json").exists():
            r,s=verify("literature",d);formal=load(OUT/"confirmation.json");ids={x["id"]:x["sha256"] for x in formal["scenarios"]}
            require(all(ids[x["id"]]==x["sha256"] for x in r["scenarios"]),"Literature/confirmation scenario mismatch")
            runs=r["runs"]+[x for x in formal["runs"] if x["scenario"] in s]
            stats=dict(summary=summary(runs),comparisons={n:analyze_pair(runs,s,chosen,n) for n in r["methods"]})
            save(OUT/"literature_statistics.json",stats)
    else:run_stage(d,args.stage,args.workers)


if __name__=="__main__":main()
