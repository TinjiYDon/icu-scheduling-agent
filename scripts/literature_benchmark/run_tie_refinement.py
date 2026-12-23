"""Second development iteration: preserve default when T is tied, refine LOS."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from math import ceil
from statistics import mean
from time import perf_counter
from pathlib import Path
import json

from evaluation import check_assignment, evaluate_trace, scenario_digest, score_at, simulate
from run_stability_benchmark import CONFIGS, HIGH, LOADS, group, make_scenario, pressure_for, summarize, save, load
from run_tie_optimization import (OUT as PRIOR, BASE, QUALITY, DEV_TARGET, prepare as previous_prepare, fresh_pool as third_pool,
                                  exact_trajectory as old_trajectory, add_features as old_features, sha)
from stability_model import priority_cutoff
from tie_choice import StableTieChoice
from tie_refinement_forecast import build_forecast


OUT=PRIOR.parent/"icu_tie_refinement"
COHORT=OUT/"clinical_cohort.json"
FIRST="trunc_short_fifo"
REF_RULES={
    "preserve_previous":("trunc_short_fifo","old"),
    "preserve_fifo":("fifo","old"),
    "static_short":("trunc_short","static"),
    "static_short_fifo":("trunc_short_fifo","static"),
    "trend_short":("trunc_short","trend"),
    "trend_short_fifo":("trunc_short_fifo","trend"),
    "preserve_correction":("correction","old"),
    "static_correction":("correction","static"),
    "static_lookahead":("lookahead","static"),
    "preserve_overflow_release":("overflow_release","static"),
}
DEV_SEEDS=tuple(range(110101,110113))
TEST_SEEDS=tuple(range(120101,120125))
LAYOUT_SEEDS=tuple(range(130101,130109))
SPECS={"development":([40,80],DEV_SEEDS,"equal",tuple(LOADS)),
       "confirmation":([40,80],TEST_SEEDS,"equal",tuple(LOADS)),
       "capacity_sensitivity":([80],LAYOUT_SEEDS,"proportional",("high","surge"))}


def prepare():
    _,design,old=previous_prepare()
    forecast=build_forecast()
    meta=load(COHORT)["metadata"]
    if meta["candidate_rank_start_one_based"]!=8501 or meta["candidate_rank_end_one_based"]!=11500:
        raise ValueError("Fourth cohort range changed")
    protocol=dict(prior_experiment_sha256={n:sha(PRIOR/n) for n in ("protocol.json","selection.json","confirmation_statistics.json","confirmation_validation.json")},
                  fresh_cohort_sha256=sha(COHORT),prior_development_cohort_sha256=sha(PRIOR/"clinical_cohort.json"),fresh_candidate_ranks=[8501,11500],
                  old_protocol=old,forecast=forecast,candidates={k:list(v) for k,v in REF_RULES.items()},
                  stages={k:dict(beds=b,seeds=list(s),layout=l,loads=list(v)) for k,(b,s,l,v) in SPECS.items()},
                  reason="First independent confirmation did not show joint wait and movement improvement. Preserve it unchanged. Treat its 1323 subjects as second development, use new seeds, freeze next candidate before testing the fourth pool.",
                  rule="Preserve default exact assignment if it already minimizes fourth cost, skip the tie solve when pure admission cost is constant. Static and trend estimators fit older 1068+1264 only. Existing H and prior raw priority/matching budget unchanged.",
                  selection="On second development high+surge, require matching/admission delta>=-.5pp, high-priority wait<=+.1h, overall weighted wait<=+.1h, median feature+solve ratio<=2. Joint target >=2% move reduction and >=.025h weighted wait reduction plus both directional nonincreases in each of two disjoint seed halves. Select maximize min(move reduction/.02, wait reduction/.025h) among qualifiers. If none, choose best safeguarded directional joint point improvements with same rank, explicitly flag target not met; if none directional, stop without fresh validation. Keep first rule as control, never choose from fourth-pool outcomes.",
                  confirmation="24 new event seed clusters, 40/80 beds, all 4 loads. Primary high+surge paired differences vs original exact default, dual one-sided 95% upper bounds <0. Overall safeguards same as first tie experiment. Included first-rule and preserved-first-rule as diagnostic controls. Capacity-proportional 80beds, high/surge, eight other seeds. No new literature comparison needed for fourth-level tie change on mathematically same model.")
    path=OUT/"protocol.json"
    if path.exists():
        if load(path)!=protocol:
            raise ValueError("Refinement protocol changed")
    else:
        save(path,protocol)
    return third_pool(),design,protocol


def methods_for(stage):
    if stage=="development":
        return (BASE,FIRST,*REF_RULES)
    selected=load(OUT/"selection.json")["chosen"]
    if not selected:
        raise RuntimeError("No directional safe refinement selected")
    return tuple(dict.fromkeys((BASE,FIRST,selected,"preserve_previous","preserve_fifo")))


def features(rows,s,design,protocol,previous,admitted,t,history,name):
    oldname,variant=REF_RULES[name]
    old_features(rows,s,design,protocol["old_protocol"],previous,admitted,t,history,oldname)
    if variant=="old":
        return
    forecast=protocol["forecast"]
    for r in rows:
        p=r["pid"]
        initial=s["patients"][p]["scores"][0]
        g=group(initial)
        z=r["zone"]
        spent=t-admitted[p] if p in previous else 0
        elapsed=min(6,max(0,t-r["arrival"]))
        direction=int(r["score"]>initial)-int(r["score"]<initial)
        r["tie_los_steps"]=forecast["static"][g][z] if variant=="static" else forecast["trend"][g][z][str(elapsed)][str(direction)]
        r["horizon_cost"]=forecast["horizon"][g][z][spent]
        r["release_cost"]=forecast["release"][g][z]


def policy_for(name,s,design):
    from run_tie_optimization import make_policy,RULES
    if name in (BASE,FIRST):
        return make_policy(name,s,design)
    oldname,_=REF_RULES[name]
    rule,_=RULES[oldname]
    return StableTieChoice(CONFIGS["budget_010"],pressure_for(s,design),"pressure_queue",rule)


def refined_trajectory(name,s,design,protocol):
    if name in (BASE,FIRST):
        return old_trajectory(name,s,design,protocol["old_protocol"])
    policy=policy_for(name,s,design)
    admitted={p:0 for p in s["initial"]}
    history=Counter()
    audits=[]
    tick=0

    def decide(rows,zones,previous,M):
        nonlocal tick
        features(rows,s,design,protocol,previous,admitted,tick,history,name)
        begin=perf_counter()
        assignment=policy(rows,zones,previous,M)
        elapsed=perf_counter()-begin
        f=check_assignment(rows,zones,previous,M,assignment)
        _,_,_,best=priority_cutoff(rows,zones,previous)
        if f[1]!=best:
            raise AssertionError("Raw priority changed")
        audits.append(dict(guard=dict(policy.last_audit),solver_stats=dict(policy.last_stats),solver_seconds=elapsed))
        history.update(p for p,b in previous.items() if assignment[p]!=b)
        admitted.update({p:tick for p in set(assignment)-set(previous)})
        tick+=1
        return assignment

    r=simulate(s,decide,s["move_budget"],HIGH)
    if r["metrics"]["fallback_count"] or len(audits)!=s["horizon"]:
        raise AssertionError("Refined rolling fallback")
    previous=dict(s["initial"])
    high=0
    for t,step in enumerate(r["trace"]):
        step.update(audits[t]);step["priority_loss"]=0
        high+=sum(score_at(s["patients"][p],t)>=HIGH for p,b in previous.items() if p in step["assignment"] and step["assignment"][p]!=b)
        previous=step["assignment"]
    r["metrics"].update(repeat_moves=sum(max(0,v-1) for v in history.values()),high_score_moves=high,priority_loss_steps=0,solver_mean_ms=1000*mean(x["solver_seconds"] for x in audits))
    return dict(method=name,**r)


def one_job(job):
    sid,s,methods,design,protocol=job
    start=perf_counter()
    return sid,[dict(scenario=sid,**refined_trajectory(name,s,design,protocol)) for name in methods],perf_counter()-start


def scenarios_for(pool,design,stage):
    beds,seeds,layout,levels=SPECS[stage]
    records=[]
    for b in beds:
        for level in levels:
            for seed in seeds:
                s=make_scenario(pool,design,seed=seed,beds=b,level=level,layout=layout)
                records.append(dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return records


def run_stage(pool,design,protocol,stage,workers):
    records=scenarios_for(pool,design,stage)
    methods=methods_for(stage)
    manifest=dict(protocol_sha256=sha(OUT/"protocol.json"),selection_sha256=sha(OUT/"selection.json") if stage!="development" else None,
                  scenario_hashes={r["id"]:r["sha256"] for r in records},methods=list(methods),
                  source_sha256={n:sha(Path(__file__).with_name(n)) for n in ("run_tie_refinement.py","tie_choice.py","tie_refinement_forecast.py","pressure_tie.py","pressure_exact.py","run_tie_optimization.py")})
    checkpoint=OUT/f"{stage}_checkpoint.jsonl"
    done={}
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            if json.loads(next(stream))!=manifest:
                raise ValueError("Refinement checkpoint mismatch")
            for line in stream:
                if line.strip():
                    x=json.loads(line);done[x["id"]]=x["runs"]
    else:
        checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    jobs=[(r["id"],r["scenario"],methods,design,protocol) for r in records if r["id"] not in done]
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            for future in as_completed([executor.submit(one_job,j) for j in jobs]):
                sid,runs,elapsed=future.result();done[sid]=runs
                stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
                if len(done)%12==0 or len(done)==len(records):
                    print(f"{stage} {len(done)}/{len(records)} total {perf_counter()-start:.2f}s",flush=True)
    runs=[r for item in records for r in done[item["id"]]]
    result=dict(stage=stage,scenarios=records,runs=runs,methods=list(methods),summary=summarize(runs),manifest=manifest)
    save(OUT/f"{stage}.json",result)
    try:
        checkpoint.unlink()
    except PermissionError:
        print("Complete result saved, checkpoint cleanup deferred",flush=True)
    return result


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=("freeze",*SPECS))
    parser.add_argument("--workers",type=int,default=4)
    args=parser.parse_args()
    dev,design,protocol=prepare()
    if args.stage!="freeze":
        pool=dev if args.stage=="development" else load(COHORT)["profiles"]
        run_stage(pool,design,protocol,args.stage,args.workers)


if __name__=="__main__":
    main()
