"""Frozen, paired waiting-objective development and independent confirmation."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

import numpy as np

from evaluation import check_assignment, evaluate_trace, scenario_digest, score_at, simulate
from pressure_exact import PressureGuardedPolicy
from run_stability_benchmark import CONFIGS, HIGH, LOADS, METRICS, make_scenario, prepare as original_design, pressure_for, trajectory, save, load
from stability_model import priority_cutoff
from verify_experiment import direct_totals, close, require


ROOT = Path(__file__).resolve().parents[3] / "output"
OUT = ROOT / "icu_waiting_optimization"
DEV = ROOT / "icu_tie_refinement" / "clinical_cohort.json"
TEST = OUT / "clinical_cohort.json"
BASE = "exact_default"
TIE = "static_short_fifo"
LITERATURE = ("oreilly", "vancroonenburg_c36", "wan_adapt")
# horizon (2h steps), age penalty, estimator, observed arrival-rate switch, per-step score loss limit
CANDIDATES = {
    "strict_fifo": (12, 1.0, "fifo", False, 0),
    "strict_h24": (12, .20, "static", False, 0),
    "strict_h48": (24, .15, "trend", True, 0),
    "strict_h96": (48, .10, "trend", True, 0),
    "flex1_h24": (12, .20, "static", True, 1),
    "flex1_h48": (24, .15, "trend", True, 1),
    "flex2_h96": (48, .10, "trend", True, 2),
    "flex1_fair": (24, .50, "trend", True, 1),
}
AGE_GUARD = 6
LOSS_BUDGET_BP = 1500
MARGINS = dict(matching=-.005, admission=-.005, high_wait=.10, high_6h=-.01,
               move_ratio=1.05, p90_wait=1., overall_wait=.10, dynamic_high_wait=.05)
MIN_WAIT_REDUCTION = .01
SPECS = {
    "development": ((40,80), tuple(range(140101,140117)), "equal", tuple(LOADS)),
    "confirmation": ((40,80), tuple(range(150101,150133)), "equal", tuple(LOADS)),
    "capacity_sensitivity": ((80,), tuple(range(160101,160113)), "proportional", ("high","surge")),
    "literature": ((40,80), tuple(range(150101,150109)), "equal", ("high","surge")),
}
EXTRA = ("dynamic_high_wait_h_per_applicant", "max_wait_h", "low_p90_wait_h", "priority_loss_score", "low_admissions", "score_loss_per_100_low_admissions", "severe_violations", "reference_improvements")
PAIR_METRICS = ("weighted_wait_h_per_applicant", "mean_wait_h", "p90_wait_h", "max_wait_h", "low_p90_wait_h",
                "high_mean_wait_h", "high_p90_wait_h", "high_6h_rate", "dynamic_high_wait_h_per_applicant",
                "matching_rate", "admission_rate", "moves_per_100_patient_days", "repeat_moves", "high_score_moves", "occupancy")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources():
    names = ("run_waiting_optimization.py", "waiting_model.py", "waiting_forecast.py", "pressure_exact.py",
             "pressure_model.py", "stability_model.py", "evaluation.py", "run_stability_benchmark.py",
             "tie_choice_certified.py", "run_tie_refinement_certified.py", "run_tie_refinement.py", "exact.py",
             "oreilly.py", "vancroonenburg.py", "wan.py")
    return {name: sha(Path(__file__).with_name(name)) for name in names}


def freeze():
    from waiting_forecast import build_forecast
    _, _, design = original_design()
    # Historical forecast training uses only batches 1–3. Batch 4 is used for selection.
    forecast = build_forecast()
    plan = dict(stage_spec={name: dict(beds=list(b), seeds=list(s), layout=l, loads=list(v)) for name,(b,s,l,v) in SPECS.items()},
                candidates={k:list(v) for k,v in CANDIDATES.items()}, age_guard_steps=AGE_GUARD, loss_budget_bp=LOSS_BUDGET_BP,
                margins=MARGINS, minimum_wait_reduction=MIN_WAIT_REDUCTION, development_cohort_sha256=sha(DEV),
                sealed_test_cohort_sha256=sha(TEST), design=design, forecast=forecast, source_sha256=sources(),
                previous_tie_rule=TIE, previous_tie_protocol_sha256=sha(DEV.parent/"protocol.json"),
                priority="Same-state exact pressure reference. Current or initial score >=4 new admission membership fixed to reference. Strict candidates retain raw W*. Flexible candidates only lower ordinary score at most one below reference low cutoff, total loss bounded each epoch and cumulatively; aged ordinary waiting >=12h protected from cross-score bypass. All solutions retain incumbents/max occupancy, R<=reference R, D<=reference D, and nonnegative cumulative matching regret relative to strict D*.",
                objective="Recompute visible queue, expected capacity releases and empirical survival curves each decision. Forecast cost integrates expected first-round occupancy over demand-weighted future checkpoints plus age penalty. Favour smaller total cost of newly admitted patients before original forecast-exposure tie; preserve reference assignment on equality. No actual future arrival, LOS, score or discharge access.",
                selection="On fourth batch only, high+surge primary. Safeguards on both all loads and high+surge; two halves of seeds improve wait; aim >=1% weighted waiting reduction. Select largest minimum half-seed reduction, then whole reduction; prefer strict if its reduction is within 0.025h of selected. If none meet target, select safest directional (or safest exploratory) with target flag false. Best strict also frozen as control when different. All candidates and outcomes retained.",
                confirmation="32 novel seed clusters, both 40/80 beds, 4 load tiers, fifth disjoint cohort. Primary high+surge weighted waiting paired seed-cluster bootstrap upper 95%<0 and >=1% point reduction. Noninferiority gates overall and high+surge: all margins above; dynamic high-score waiting also measured. 50,000 resamples. Proportional 80-bed sensitivity (12 separate seeds). Prior certified tie control. Literature adapters diagnostic on prelisted 32 high/surge scenarios, original modelling limitations retained.")
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "protocol.json"
    if path.exists():
        require(load(path)==json.loads(json.dumps(plan)), "Frozen waiting protocol differs")
    else:
        save(path, plan)
    return design, forecast, plan


def scenario_records(pool, design, stage):
    beds,seeds,layout,levels = SPECS[stage]
    return [dict(id=f"{layout}-{b}-{level}-{seed}", sha256=scenario_digest(s), scenario=s)
            for b in beds for level in levels for seed in seeds
            for s in [make_scenario(pool, design, seed=seed, beds=b, level=level, layout=layout)]]


def methods_for(stage):
    if stage == "development":
        return (BASE, *CANDIDATES)
    selected = load(OUT/"selection.json")
    if stage == "literature":
        return LITERATURE
    return tuple(dict.fromkeys(x for x in (BASE, TIE, selected["chosen"], selected["best_strict"]) if x))


def policy_for(name, scenario, design):
    if name == BASE:
        return PressureGuardedPolicy(CONFIGS["budget_010"], pressure_for(scenario,design),"pressure_queue")
    from waiting_model import WaitingPolicy
    return WaitingPolicy(CONFIGS["budget_010"], pressure_for(scenario,design),"pressure_queue",
                         loss_limit=CANDIDATES[name][-1], age_guard_steps=AGE_GUARD, loss_budget_bp=LOSS_BUDGET_BP)


def fill_features(rows, scenario, design, forecast, name, previous, admitted, tick, arrivals):
    from run_stability_benchmark import group
    for r in rows:
        p = r["pid"]
        initial = scenario["patients"][p]["scores"][0]
        r["initial_score"] = initial
        spent = tick-admitted[p] if p in previous else 0
        r["remaining_est_steps"] = design["forecast"][group(initial)][spent]
    arrivals.append(sum(r["arrival"]==tick and r["pid"] not in previous for r in rows))
    if name not in CANDIDATES:
        return
    from waiting_forecast import apply_waiting_features
    horizon, age_weight, variant, online_arrivals, _ = CANDIDATES[name]
    return apply_waiting_features(rows,previous,admitted,tick,forecast,beds=len(scenario["zones"]),
                                 horizon=horizon,age_weight=age_weight,variant=variant,
                                 arrival_rate=mean(arrivals[-6:]) if online_arrivals else 0.)


def add_metrics(scenario, result):
    trace = result["trace"]
    new = {p: v for p,v in scenario["patients"].items() if not v["incumbent"]}
    first = {p: step["t"] for step in trace for p in step["new"]}
    horizon, dt = scenario["horizon"], scenario["step_hours"]
    waits = {p: dt*(first.get(p,horizon)-v["arrival"]) for p,v in new.items()}
    low = [waits[p] for p,v in new.items() if v["scores"][0]<HIGH]
    severe_wait = sum(dt*sum(score_at(new[p],t)>=HIGH for t in range(v["arrival"],first.get(p,horizon))) for p,v in new.items())
    loss = sum(step.get("priority_loss",0)//100 for step in trace)
    low_admits = sum(v["scores"][0]<HIGH and score_at(v,first[p])<HIGH for p,v in new.items() if p in first)
    result["metrics"].update(dynamic_high_wait_h_per_applicant=severe_wait/len(new), max_wait_h=max(waits.values()),
        low_p90_wait_h=float(np.quantile(low,.9)) if low else None, priority_loss_score=loss,low_admissions=low_admits,
        score_loss_per_100_low_admissions=100*loss/low_admits if low_admits else 0.,
        severe_violations=sum(not step.get("guard",{}).get("severe_equal",True) for step in trace),
        reference_improvements=sum(step.get("guard",{}).get("waiting_cost",0)<step.get("guard",{}).get("ref_waiting_cost",0) for step in trace))
    return result


def waiting_trajectory(name, scenario, design, forecast):
    if name in LITERATURE:
        return add_metrics(scenario,trajectory(scenario,name,design))
    if name == TIE:
        from run_tie_refinement_certified import certified_trajectory
        return add_metrics(scenario,certified_trajectory(name,scenario,design,load(DEV.parent/"protocol.json")))
    policy = policy_for(name,scenario,design)
    admitted = {p:0 for p in scenario["initial"]}
    arrivals, audits = [], []
    moved = Counter()
    high_moves = 0

    def decide(rows,zones,previous,M):
        nonlocal high_moves
        tick = len(audits)
        begin = perf_counter()
        fill_features(rows,scenario,design,forecast,name,previous,admitted,tick,arrivals)
        assignment = policy(rows,zones,previous,M)
        elapsed = perf_counter()-begin
        f = check_assignment(rows,zones,previous,M,assignment)
        best = priority_cutoff(rows,zones,previous)[3]
        changes = [p for p,b in previous.items() if assignment[p]!=b]
        moved.update(changes)
        high_moves += sum(score_at(scenario["patients"][p],tick)>=HIGH for p in changes)
        admitted.update({p:tick for p in set(assignment)-set(previous)})
        audits.append(dict(guard=dict(policy.last_audit),solver_stats=dict(policy.last_stats),solver_seconds=elapsed,priority_loss=best-f[1]))
        return assignment

    result = simulate(scenario,decide,scenario["move_budget"],HIGH)
    require(result["metrics"]["fallback_count"]==0 and len(audits)==scenario["horizon"],"Waiting solver failure")
    for step,audit in zip(result["trace"],audits):
        step.update(audit)
    result["metrics"].update(repeat_moves=sum(max(0,n-1) for n in moved.values()),high_score_moves=high_moves,
                              priority_loss_steps=sum(a["priority_loss"]>0 for a in audits),
                              solver_mean_ms=1000*mean(a["solver_seconds"] for a in audits))
    return add_metrics(scenario,dict(method=name,**result))


def summary(runs):
    by_name = {}
    for run in runs:
        by_name.setdefault(run["method"],[]).append(run["metrics"])
    return {name:dict(n=len(ms),**{k:mean(vals) if vals else None for k in (*METRICS,*EXTRA)
                                   for vals in [[m[k] for m in ms if m.get(k) is not None]]}) for name,ms in by_name.items()}


def one_job(payload):
    record, names, design, forecast = payload
    return record["id"], [dict(scenario=record["id"],**waiting_trajectory(name,record["scenario"],design,forecast)) for name in names]


def run_stage(design, forecast, stage, workers):
    pool = load(DEV if stage=="development" else TEST)["profiles"]
    records = scenario_records(pool,design,stage)
    names = methods_for(stage)
    manifest = dict(protocol_sha256=sha(OUT/"protocol.json"),selection_sha256=None if stage=="development" else sha(OUT/"selection.json"),
                    scenarios={x["id"]:x["sha256"] for x in records},methods=list(names),source_sha256=sources())
    checkpoint = OUT/f"{stage}_checkpoint.jsonl"
    done = {}
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Incompatible waiting checkpoint")
            for line in stream:
                if line.strip():
                    rec=json.loads(line); done[rec["id"]]=rec["runs"]
    else:
        checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    path = OUT/f"{stage}.json"
    if path.exists():
        existing=load(path)
        require(existing["manifest"]==manifest,"Existing result differs from protocol")
        return existing
    started = perf_counter()
    jobs = [(x,names,design,forecast) for x in records if x["id"] not in done]
    with checkpoint.open("a",encoding="utf-8") as stream, ProcessPoolExecutor(max_workers=workers) as executor:
        for f in as_completed([executor.submit(one_job,job) for job in jobs]):
            sid,runs=f.result(); done[sid]=runs
            stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%12==0 or len(done)==len(records):
                print(stage,len(done),"/",len(records),"seconds",round(perf_counter()-started,1),flush=True)
    runs = [run for record in records for run in done[record["id"]]]
    result = dict(stage=stage,methods=list(names),scenarios=records,runs=runs,summary=summary(runs),manifest=manifest)
    save(path,result)
    try:
        checkpoint.unlink()
    except PermissionError:
        print("Completed checkpoint retained",flush=True)
    return result


def subset(runs, scenarios, condition):
    ids = {sid for sid,s in scenarios.items() if condition(s)}
    return [r for r in runs if r["scenario"] in ids],{sid:scenarios[sid] for sid in ids}


def restore(result):
    scenarios = {}
    for record in result["scenarios"]:
        s = record["scenario"]
        s["zones"]={int(b):g for b,g in s["zones"].items()}
        require(scenario_digest(s)==record["sha256"],"Scenario digest changed")
        scenarios[record["id"]]=s
    return scenarios


def point_safeguards(candidate, reference):
    return dict(matching=candidate["matching_rate"]-reference["matching_rate"]>=MARGINS["matching"],
        admission=candidate["admission_rate"]-reference["admission_rate"]>=MARGINS["admission"],
        high_wait=candidate["high_mean_wait_h"]-reference["high_mean_wait_h"]<=MARGINS["high_wait"],
        high_6h=candidate["high_6h_rate"]-reference["high_6h_rate"]>=MARGINS["high_6h"],
        moves=candidate["moves_per_100_patient_days"]<=MARGINS["move_ratio"]*reference["moves_per_100_patient_days"],
        tail=candidate["p90_wait_h"]-reference["p90_wait_h"]<=MARGINS["p90_wait"],
        dynamic_high_wait=candidate["dynamic_high_wait_h_per_applicant"]-reference["dynamic_high_wait_h_per_applicant"]<=MARGINS["dynamic_high_wait"],
        weighted_wait=candidate["weighted_wait_h_per_applicant"]-reference["weighted_wait_h_per_applicant"]<=MARGINS["overall_wait"],
        no_failures=candidate["fallback_count"]==candidate["severe_violations"]==0)


def select(result,scenarios):
    runs=result["runs"]
    heavy,hs=subset(runs,scenarios,lambda s:s["level"] in ("high","surge"))
    overall,high=summary(runs),summary(heavy)
    seeds=sorted({s["seed"] for s in hs.values()}); halves=(set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))
    parts=[summary(subset(heavy,hs,lambda s:s["seed"] in h)[0]) for h in halves]
    metric="weighted_wait_h_per_applicant"
    candidates={}
    for name in CANDIDATES:
        delta=high[BASE][metric]-high[name][metric]
        half=[x[BASE][metric]-x[name][metric] for x in parts]
        safe={"overall":point_safeguards(overall[name],overall[BASE]),"heavy":point_safeguards(high[name],high[BASE])}
        passes=all(all(x.values()) for x in safe.values())
        candidates[name]=dict(safe=passes,checks=safe,wait_drop=delta,reduction=delta/high[BASE][metric],half_drops=half,
                              qualified=passes and delta>=MIN_WAIT_REDUCTION*high[BASE][metric] and min(half)>0,
                              directional=passes and delta>0)
    def choose(names):
        for field in ("qualified","directional","safe"):
            eligible=[n for n in names if candidates[n][field]]
            if eligible:
                return max(eligible,key=lambda n:(min(candidates[n]["half_drops"]),candidates[n]["wait_drop"],n))
        return None
    best_strict=choose([n for n in CANDIDATES if CANDIDATES[n][-1]==0])
    chosen=choose(list(CANDIDATES))
    if chosen and best_strict and candidates[best_strict]["qualified"]==candidates[chosen]["qualified"] and candidates[best_strict]["wait_drop"]>=candidates[chosen]["wait_drop"]-.025:
        chosen=best_strict
    if chosen is None:
        chosen=max(CANDIDATES,key=lambda n:(candidates[n]["wait_drop"],n))
    return dict(chosen=chosen,best_strict=best_strict,qualified=candidates[chosen]["qualified"],candidates=candidates,overall=overall,heavy=high)


def analyze_pair(runs,scenarios,name,reference):
    lookup={(r["scenario"],r["method"]):r["metrics"] for r in runs}
    seeds=sorted({s["seed"] for s in scenarios.values()})
    draw=np.random.default_rng(20261222).integers(0,len(seeds),size=(50000,len(seeds)))
    results={}
    for metric in PAIR_METRICS:
        a=[];b=[]
        for seed in seeds:
            ids=[sid for sid,s in scenarios.items() if s["seed"]==seed and lookup[sid,name].get(metric) is not None and lookup[sid,reference].get(metric) is not None]
            if not ids:
                continue
            a.append(mean(lookup[sid,name][metric] for sid in ids)); b.append(mean(lookup[sid,reference][metric] for sid in ids))
        if len(a)!=len(seeds):
            continue
        a,b=np.array(a),np.array(b); diff=a-b
        boot=diff[draw].mean(axis=1)
        row=dict(candidate_mean=float(a.mean()),reference_mean=float(b.mean()),difference=float(diff.mean()),
                 lower_95=float(np.quantile(boot,.05)),upper_95=float(np.quantile(boot,.95)),
                 ci95=[float(x) for x in np.quantile(boot,[.025,.975])])
        if metric=="moves_per_100_patient_days" and b.mean()>0 and np.all(b[draw].mean(axis=1)>0):
            row.update(ratio=float(a.mean()/b.mean()),ratio_upper_95=float(np.quantile(a[draw].mean(axis=1)/b[draw].mean(axis=1),.95)))
        results[metric]=row
    return results


def interval_safeguards(x):
    return dict(matching=x["matching_rate"]["lower_95"]>=MARGINS["matching"],admission=x["admission_rate"]["lower_95"]>=MARGINS["admission"],
        high_wait=x["high_mean_wait_h"]["upper_95"]<=MARGINS["high_wait"],high_6h=x["high_6h_rate"]["lower_95"]>=MARGINS["high_6h"],
        moves=x["moves_per_100_patient_days"]["ratio_upper_95"]<=MARGINS["move_ratio"],tail=x["p90_wait_h"]["upper_95"]<=MARGINS["p90_wait"],
        dynamic_high_wait=x["dynamic_high_wait_h_per_applicant"]["upper_95"]<=MARGINS["dynamic_high_wait"],
        weighted_wait=x["weighted_wait_h_per_applicant"]["upper_95"]<=MARGINS["overall_wait"])


def analyze(result,scenarios,chosen):
    runs=result["runs"]; names=tuple(result["methods"])
    heavy,hs=subset(runs,scenarios,lambda s:s["level"] in ("high","surge"))
    overall={n:analyze_pair(runs,scenarios,chosen,n) for n in names if n!=chosen}
    high={n:analyze_pair(heavy,hs,chosen,n) for n in names if n!=chosen}
    x=high[BASE]["weighted_wait_h_per_applicant"]
    accept=dict(weighted_wait_reduction=x["upper_95"]<0,practical_reduction=-x["difference"]>=MIN_WAIT_REDUCTION*x["reference_mean"],
                ordinary_wait_reduction=high[BASE]["mean_wait_h"]["upper_95"]<0,
                overall=interval_safeguards(overall[BASE]),heavy=interval_safeguards(high[BASE]))
    by_load={}
    for level in sorted({s["level"] for s in scenarios.values()}):
        r,ss=subset(runs,scenarios,lambda s:s["level"]==level)
        by_load[level]=dict(summary=summary(r),comparisons={n:analyze_pair(r,ss,chosen,n) for n in names if n!=chosen})
    by_size={str(b):summary(subset(heavy,hs,lambda s:len(s["zones"])==b)[0]) for b in sorted({len(s["zones"]) for s in hs.values()})}
    return dict(chosen=chosen,summary=summary(runs),heavy_summary=summary(heavy),overall_comparisons=overall,heavy_comparisons=high,
                by_load=by_load,heavy_by_size=by_size,acceptance=accept,seed_clusters=len({s["seed"] for s in scenarios.values()}),bootstrap_draws=50000)


def audit(result, design, forecast, stage):
    from verify_waiting_optimization import audit_stage
    return audit_stage(result, design, forecast, stage)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=("freeze","development","select","confirmation","capacity_sensitivity","literature","verify"))
    parser.add_argument("--workers",type=int,default=4)
    args=parser.parse_args()
    d,f,_=freeze()
    if args.stage=="freeze":
        return
    if args.stage=="select":
        result=load(OUT/"development.json"); scenarios,validation=audit(result,d,f,"development")
        selected=select(result,scenarios)
        save(OUT/"development_validation.json",validation); save(OUT/"selection.json",selected)
        print("Selection",selected["chosen"],selected["best_strict"],"target",selected["qualified"],flush=True)
        for name,rec in selected["candidates"].items():
            print(name,rec,flush=True)
    elif args.stage=="verify":
        chosen=load(OUT/"selection.json")["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            result=load(OUT/f"{stage}.json"); scenarios,validation=audit(result,d,f,stage)
            statistics=analyze(result,scenarios,chosen)
            save(OUT/f"{stage}_statistics.json",statistics);save(OUT/f"{stage}_validation.json",validation)
            print(stage,statistics["acceptance"],validation,flush=True)
        if (OUT/"literature.json").exists():
            result=load(OUT/"literature.json"); ss,validation=audit(result,d,f,"literature")
            original=load(OUT/"confirmation.json"); runs=result["runs"]+[r for r in original["runs"] if r["scenario"] in ss]
            names=tuple(dict.fromkeys(r["method"] for r in runs))
            stats=dict(summary=summary(runs),comparisons={n:analyze_pair(runs,ss,chosen,n) for n in names if n!=chosen})
            save(OUT/"literature_statistics.json",stats);save(OUT/"literature_validation.json",validation)
    else:
        run_stage(d,f,args.stage,args.workers)


if __name__=="__main__":
    main()
