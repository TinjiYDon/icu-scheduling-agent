"""Optimize equal-objective decisions and confirm them on a third cohort."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
import json
from math import ceil
from pathlib import Path
from statistics import mean
from time import perf_counter

from evaluation import check_assignment, evaluate_trace, scenario_digest, score_at, simulate, state_rows
from pressure_exact import PressureGuardedPolicy as BasePolicy
from run_pressure_confirmation import OUT as PREVIOUS, freeze as previous_freeze
from run_stability_benchmark import CONFIGS, HIGH, LOADS, duration, group, make_scenario, pressure_for, summarize, trajectory, save, load
from stability_model import priority_cutoff


OUT = PREVIOUS.parent / "icu_tie_optimization"
COHORT = OUT/"clinical_cohort.json"
BASE = "exact_default"
RULES = {
    "mean_short":("short",False), "fifo":("fifo",False), "mean_short_fifo":("short_fifo",False),
    "repeat":("repeat",False), "mean_short_repeat":("short_repeat",False),
    "trunc_short":("short",True), "trunc_short_fifo":("short_fifo",True),
    "trunc_short_repeat":("short_repeat",True), "lookahead":("lookahead",True), "correction":("correction",True),
    "overflow":("overflow",False), "overflow_release":("overflow_release",False),
}
DEV_SEEDS = tuple(range(80801,80813))
TEST_SEEDS = tuple(range(90901,90925))
ROBUST_SEEDS = tuple(range(100901,100909))
SPECS = {"development":([40,80],DEV_SEEDS,"equal",tuple(LOADS)),
         "confirmation":([40,80],TEST_SEEDS,"equal",tuple(LOADS)),
         "capacity_sensitivity":([80],ROBUST_SEEDS,"proportional",("high","surge"))}
QUALITY = dict(matching=-.005,admission=-.005,high_wait=.10,overall_weighted_wait=.10)
DEV_TARGET = dict(min_move_reduction=.02,min_weighted_wait_reduction=.025,max_median_time_ratio=2.0)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def forecast_table(dev):
    """Dev-only expected occupied time within 12 decision periods.

    Conditional on survival to the already observed occupied duration.
    Score-zone strata shrink toward score-level mean with 10 pseudo-cases.
    Integer values are tenths of a two-hour period.
    """
    all_durations = [duration(p) for p in dev]
    groups = ("0","1-3","4-6","7+")
    zones = sorted({p["zone"] for p in dev})
    table = {}
    for g in groups:
        table[g] = {}
        for z in zones:
            table[g][z] = []
            for spent in range(60):
                global_alive = [min(12,d-spent) for d in all_durations if d>spent]
                grouped = [min(12,duration(p)-spent) for p in dev if group(p["scores"][0])==g and duration(p)>spent]
                stratified = [min(12,duration(p)-spent) for p in dev if group(p["scores"][0])==g and p["zone"]==z and duration(p)>spent]
                center = mean(grouped) if len(grouped)>=10 else mean(global_alive) if global_alive else 1
                value = (sum(stratified)+10*center)/(len(stratified)+10)
                table[g][z].append(max(1,round(10*value)))
    return table


def release_table(dev):
    groups = ("0","1-3","4-6","7+")
    zones = sorted({p["zone"] for p in dev})
    result = {}
    for g in groups:
        population = [p for p in dev if group(p["scores"][0])==g]
        center = mean(duration(p)<=12 for p in population) if population else mean(duration(p)<=12 for p in dev)
        result[g]={}
        for z in zones:
            local=[p for p in population if p["zone"]==z]
            prob=(sum(duration(p)<=12 for p in local)+20*center)/(len(local)+20)
            result[g][z]=10-min(10,round(20*prob))
    return result


def prepare():
    # The previous confirmation pool is now development data. Its historical
    # outcomes are never used for the frozen LOS forecast, which still uses
    # the original 356 development subjects only.
    old_pool,design,prior = previous_freeze()
    source = load(PREVIOUS.parent/"icu_stability_benchmark"/"clinical_cohort.json")
    ids = set(design["dev_ids"])
    original_dev = [p for p in source["profiles"] if p["profile_id"] in ids]
    if len(original_dev)!=len(ids):
        raise ValueError("Original forecast development pool changed")
    forecast = forecast_table(original_dev)
    metainfo = load(COHORT)["metadata"]
    protocol = dict(previous_confirmation_cohort_sha256=sha(PREVIOUS/"clinical_cohort.json"),
                    previous_confirmation_protocol_sha256=sha(PREVIOUS/"protocol.json"),
                    new_cohort_sha256=sha(COHORT),fresh_candidate_ranks=[5501,8500],
                    original_forecast=design["forecast"],tie_forecast=forecast,release_cost=release_table(original_dev),
                    candidates={k:list(v) for k,v in RULES.items()},base=BASE,
                    stages={k:dict(beds=b,seeds=list(s),layout=l,loads=list(levels)) for k,(b,s,l,levels) in SPECS.items()},
                    quality=QUALITY,development_target=DEV_TARGET,
                    tie_definition="Original exact W,D*,R,D,H and cumulative guard immutable on each state. Fourth integer additive tie cost only, FIFO deterministic order among interchangeable equal-cost admissions. Mean version uses frozen conditional LOS; truncated version uses 10×dev-only expected occupancy over next 12 periods, score-zone shrinkage 10 cases. Correction chance proxy = ceil(10*capacity/max(capacity,current visible preferred-zone demand)), range 1–10. Overflow tie costs only on mismatched cutoff-tie admissions: 9−clip(mandatory preferred-zone demand−capacity,0,9); overflow_release adds 10−min(10,round(20p)), where p is dev-only 24h discharge probability by score-zone, shrunk by 20 cases to score-level mean.",
                    development_rule="Use previous 1264-subject pool, new dev events. High+surge pooled: both mean weighted wait and mean moves improve (at least .025h and 2% respectively), match/admit difference no worse than -.5pp, high wait <=+.10h, all-load weighted wait <=+.10h and no failures; paired median runtime ratio<=2. Among qualified minimize worst of high-load wait/move ratios, then mean wait, then name. If none qualify, choose best quality/time-qualified candidate by same worst-ratio criterion and explicitly label no joint target met. No fresh test outcomes used.",
                    confirmation_rule="Fixed selected rule vs default exact, 24 new seed clusters and a wholly disjoint clinical pool. High+surge paired mean wait and movement differences plus one-sided 95% upper bounds; both upper<0 needed to claim joint reliable improvement. All-load safeguards and per-load/size results; new exact same-state objectives and actual timing. CP pressure and current anchors on all confirmation stages. Capacity sensitivity uses independent 8 seeds, proportional 80 beds high/surge only.")
    if metainfo["candidate_rank_start_one_based"]!=5501 or metainfo["candidate_rank_end_one_based"]!=8500:
        raise ValueError("Fresh clinical cohort range not as frozen")
    path = OUT/"protocol.json"
    if path.exists():
        if load(path)!=protocol:
            raise ValueError("Tie experiment plan differs from frozen protocol")
    else:
        save(path,protocol)
    return old_pool,design,protocol


def fresh_pool():
    return load(COHORT)["profiles"]


def methods_for(stage):
    if stage=="development":
        return (BASE,*RULES)
    chosen = load(OUT/"selection.json")["chosen"]
    return tuple(dict.fromkeys((BASE,chosen,"fifo","pressure_queue","current")))


def add_features(rows,s,design,protocol,previous,admitted,t,move_counts,name):
    new_rule = RULES.get(name)
    truncated = new_rule[1] if new_rule else False
    capacities = Counter(s["zones"].values())
    demand = Counter(r["zone"] for r in rows)
    if new_rule:
        _,required,_,_ = priority_cutoff(rows,s["zones"],previous)
        mandatory = Counter(r["zone"] for r in rows if r["pid"] in previous or r["pid"] in required)
    for r in rows:
        p = r["pid"]
        spent = t-admitted[p] if p in previous else 0
        score_group = group(s["patients"][p]["scores"][0])
        r["remaining_est_steps"] = design["forecast"][score_group][spent]
        if new_rule:
            h = protocol["tie_forecast"][score_group][r["zone"]][spent]
            r["tie_los_steps"] = h if truncated else r["remaining_est_steps"]
            r["horizon_cost"] = h
            r["move_count"] = move_counts[p]
            cap = capacities[r["zone"]]
            r["correction_risk"] = max(1,ceil(10*cap/max(1,cap,demand[r["zone"]])))
            r["overflow_cost"] = 9-min(9,max(0,mandatory[r["zone"]]-cap))
            r["release_cost"] = protocol["release_cost"][score_group][r["zone"]]


def make_policy(name,s,design):
    pressure = pressure_for(s,design)
    if name==BASE:
        return BasePolicy(CONFIGS["budget_010"],pressure,"pressure_queue")
    from pressure_tie import TiePressurePolicy
    rule,_ = RULES[name]
    return TiePressurePolicy(CONFIGS["budget_010"],pressure,"pressure_queue",rule)


def exact_trajectory(name,s,design,protocol):
    policy = make_policy(name,s,design)
    admitted = {p:0 for p in s["initial"]}
    move_counts = Counter()
    records = []
    tick = 0

    def decide(rows,zones,previous,M):
        nonlocal tick
        add_features(rows,s,design,protocol,previous,admitted,tick,move_counts,name)
        start = perf_counter()
        assignment = policy(rows,zones,previous,M)
        solver_seconds = perf_counter()-start
        f = check_assignment(rows,zones,previous,M,assignment)
        _,_,_,best = priority_cutoff(rows,zones,previous)
        if f[1]!=best:
            raise AssertionError("Raw priority changed")
        records.append(dict(guard=dict(policy.last_audit),solver_stats=dict(policy.last_stats),solver_seconds=solver_seconds))
        move_counts.update(p for p,b in previous.items() if assignment[p]!=b)
        for p in set(assignment)-set(previous):
            admitted[p]=tick
        tick+=1
        return assignment

    r = simulate(s,decide,s["move_budget"],HIGH)
    if r["metrics"]["fallback_count"] or len(records)!=s["horizon"]:
        raise AssertionError("Grouped solver failed to complete rolling scenario")
    prev = dict(s["initial"])
    high_moves = 0
    for t,step in enumerate(r["trace"]):
        step.update(records[t])
        step["priority_loss"] = 0
        high_moves += sum(score_at(s["patients"][p],t)>=HIGH for p,b in prev.items() if p in step["assignment"] and b!=step["assignment"][p])
        prev=step["assignment"]
    r["metrics"].update(repeat_moves=sum(max(0,v-1) for v in move_counts.values()),high_score_moves=high_moves,
                        priority_loss_steps=0,solver_mean_ms=1000*mean(x["solver_seconds"] for x in records))
    evaluate_trace(s,r["trace"],s["move_budget"],HIGH)
    return dict(method=name,**r)


def job(payload):
    sid,s,methods,design,protocol = payload
    began = perf_counter()
    results = []
    for name in methods:
        r = trajectory(s,name,design) if name in ("pressure_queue","current") else exact_trajectory(name,s,design,protocol)
        results.append(dict(scenario=sid,**r))
    return sid,results,perf_counter()-began


def scenario_records(pool,design,stage):
    beds_values,seeds,layout,levels = SPECS[stage]
    records = []
    for beds in beds_values:
        for level in levels:
            for seed in seeds:
                s = make_scenario(pool,design,seed=seed,beds=beds,level=level,layout=layout)
                records.append(dict(id=f"{layout}-{beds}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return records


def run_stage(pool,design,protocol,stage,workers):
    records = scenario_records(pool,design,stage)
    methods = methods_for(stage)
    path = OUT/f"{stage}.json"
    checkpoint = OUT/f"{stage}_checkpoint.jsonl"
    manifest = dict(protocol_sha256=sha(OUT/"protocol.json"),selection_sha256=sha(OUT/"selection.json") if stage!="development" else None,
                    scenarios={s["id"]:s["sha256"] for s in records},methods=list(methods),
                    source_sha256={name:sha(Path(__file__).with_name(name)) for name in ("run_tie_optimization.py","pressure_tie.py","pressure_exact.py","evaluation.py","run_stability_benchmark.py")})
    done = {}
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            if json.loads(next(stream))!=manifest:
                raise RuntimeError("Tie checkpoint differs from protocol or code")
            for line in stream:
                if line.strip():
                    x=json.loads(line)
                    done[x["id"]]=x["runs"]
    else:
        checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    jobs = [(r["id"],r["scenario"],methods,design,protocol) for r in records if r["id"] not in done]
    start = perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            for future in as_completed([executor.submit(job,x) for x in jobs]):
                sid,runs,elapsed=future.result()
                done[sid]=runs
                stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n")
                stream.flush()
                print(f"{stage} {len(done)}/{len(records)} {sid} {elapsed:.1f}s, total {perf_counter()-start:.1f}s",flush=True)
    runs = [r for item in records for r in done[item["id"]]]
    result = dict(stage=stage,methods=list(methods),scenarios=records,runs=runs,summary=summarize(runs),manifest=manifest)
    save(path,result)
    try:
        checkpoint.unlink()
    except PermissionError:
        print("Complete output saved, checkpoint cleanup deferred",flush=True)
    for name,m in result["summary"].items():
        print(f"{name:22s} match={m['matching_rate']:.3%} Wwait={m['weighted_wait_h_per_applicant']:.3f} high={m['high_mean_wait_h']:.3f} moves/100d={m['moves_per_100_patient_days']:.3f}",flush=True)
    return result


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=("freeze",*SPECS))
    parser.add_argument("--workers",type=int,default=4)
    args=parser.parse_args()
    dev,design,protocol=prepare()
    if args.stage!="freeze":
        run_stage(dev if args.stage=="development" else fresh_pool(),design,protocol,args.stage,args.workers)


if __name__=="__main__":
    main()
