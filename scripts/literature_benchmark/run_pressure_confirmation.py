"""Confirm the preselected pressure-queue model on an unused clinical cohort."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
from time import perf_counter

from evaluation import scenario_digest
from run_stability_benchmark import (OUT as PRIOR, LOADS, HIGH, MARGINS, prepare,
                                     make_scenario, one_job, summarize, save, load)


OUT = PRIOR.parent / "icu_pressure_confirmation"
COHORT = OUT / "clinical_cohort.json"
PRIMARY = "pressure_queue"
METHODS = ("fcfs","score_greedy","current","oreilly","vancroonenburg_original",
           "vancroonenburg_c36","wan_adapt","budget_010","budget_005","lookahead_exact",
           PRIMARY,"pressure_90")
MAIN_SEEDS = tuple(range(50501,50513))
LAYOUT_SEEDS = tuple(range(60601,60609))
SPECS = {"confirmation":([40,80],MAIN_SEEDS,"equal"),
         "capacity_sensitivity":([80],LAYOUT_SEEDS,"proportional")}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def freeze():
    _,_,recomputed = prepare()
    design = load(PRIOR/"protocol.json")
    if json.dumps(recomputed,sort_keys=True)!=json.dumps(design,sort_keys=True):
        raise ValueError("Previously frozen clinical forecast changed")
    previous_selection = load(PRIOR/"pressure_selection.json")
    comparator = load(PRIOR/"comparator_selection.json")
    if previous_selection["chosen"]!=PRIMARY or comparator["chosen"]!="vancroonenburg_c36":
        raise ValueError("Previously selected policies changed")
    clinical = load(COHORT)
    profiles = clinical["profiles"]
    if len(profiles)<700 or len({p["profile_id"] for p in profiles})!=len(profiles):
        raise ValueError("Insufficient fresh distinct profiles")
    if {p["profile_id"] for p in profiles}&set(design["dev_ids"]+design["test_ids"]):
        raise ValueError("Fresh profile ID overlap")
    previous_paths = ("protocol.json","pressure_protocol.json","pressure_selection.json","comparator_protocol.json","comparator_selection.json","clinical_cohort.json")
    source_names = ("run_pressure_confirmation.py","run_stability_benchmark.py","pressure_model.py","stability_model.py",
                    "evaluation.py","exact.py","oreilly.py","wan.py","vancroonenburg.py")
    protocol = dict(primary=PRIMARY,methods=list(METHODS),fresh_cohort_sha256=sha(COHORT),fresh_subjects=len(profiles),
                    prior_source_sha256={name:sha(PRIOR/name) for name in previous_paths},
                    code_sha256={name:sha(Path(__file__).with_name(name)) for name in source_names},
                    design=design,stages={k:dict(beds=b,seeds=list(s),layout=l) for k,(b,s,l) in SPECS.items()},
                    primary_definition="Frozen previously development-selected queue gate; strict raw priority, 1% cumulative mismatch budget, ceil(2.5% occupied) instant cap, no additional mismatch when visible applicants exceed beds. No tuning on fresh patients.",
                    literature="Same frozen prior adaptations: O’Reilly fixed policy, Vancroonenburg reactive weighted-time adapter with mapped cost132 and development-selected cost36, Wan-inspired zone-gene NSGA-II with 50 population and 25 generations. Shared forecasts fixed from prior 356 development profiles.",
                    test="Main equal capacity 40/80 beds, four loads and 12 independent event seed clusters; capacity sensitivity 80 beds proportional layout with eight other seeds. Five-day horizon and previous evaluation definitions. Fresh, disjoint patient cohort; new events sample without within-scenario replacement; across scenarios profiles reused.",
                    primary_acceptance=dict(MARGINS),
                    statistical_rule="Paired seed-cluster bootstrap 10000 draws, one-sided 95% noninferiority/ratio bounds; one joint primary comparison with original current. Formal main fixed, capacity sensitivity and 90% gate secondary. Report each load and size separately. Surge comparison to current reports same four noninferiority bounds and whether move-rate ratio upper<=1 (diagnostic). Also report queue versus fixed 1% surge paired differences, two-sided 95% intervals; no retuning or selection from these tests.")
    path = OUT/"protocol.json"
    if path.exists():
        if load(path)!=protocol:
            # JSON normalizes tuples to lists.
            if json.dumps(load(path),sort_keys=True)!=json.dumps(protocol,sort_keys=True):
                raise ValueError("Confirmation protocol changed after freeze")
    else:
        save(path,protocol)
    return profiles,design,protocol


def scenarios_for(pool,design,stage):
    beds_values,seeds,layout = SPECS[stage]
    rows = []
    for beds in beds_values:
        for level in LOADS:
            for seed in seeds:
                scenario = make_scenario(pool,design,seed=seed,beds=beds,level=level,layout=layout)
                sid = f"{layout}-{beds}-{level}-{seed}"
                rows.append(dict(id=sid,sha256=scenario_digest(scenario),scenario=scenario))
    return rows


def run_stage(pool,design,protocol,stage,workers):
    records = scenarios_for(pool,design,stage)
    path = OUT/f"{stage}.json"
    checkpoint = OUT/f"{stage}_checkpoint.jsonl"
    manifest = dict(protocol_sha256=sha(OUT/"protocol.json"),scenarios={s["id"]:s["sha256"] for s in records},methods=list(METHODS))
    done = {}
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            if json.loads(next(stream))!=manifest:
                raise RuntimeError("Checkpoint does not match frozen confirmation")
            for line in stream:
                if line.strip():
                    record = json.loads(line)
                    done[record["id"]] = record["runs"]
    else:
        checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    jobs = [(row["id"],row["scenario"],METHODS,design) for row in records if row["id"] not in done]
    start = perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream:
        def record(sid,runs,elapsed):
            done[sid] = runs
            stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n")
            stream.flush()
            print(f"{stage} {len(done)}/{len(records)} {sid}: {elapsed:.1f}s, total {perf_counter()-start:.1f}s",flush=True)
        if workers==1:
            for job in jobs:
                record(*one_job(job))
        else:
            with ProcessPoolExecutor(max_workers=workers) as executor:
                for future in as_completed([executor.submit(one_job,job) for job in jobs]):
                    record(*future.result())
    runs = [r for row in records for r in done[row["id"]]]
    result = dict(stage=stage,methods=list(METHODS),scenarios=records,runs=runs,summary=summarize(runs),
                  protocol_sha256=manifest["protocol_sha256"],runtime_seconds=perf_counter()-start)
    save(path,result)
    try:
        checkpoint.unlink()
    except PermissionError:
        print("Complete output saved; checkpoint cleanup deferred",flush=True)
    for name,m in result["summary"].items():
        print(f"{name:30s} weighted={m['weighted_wait_h_per_applicant']:.3f} high={m['high_mean_wait_h']:.3f} "
              f"match={m['matching_rate']:.2%} admit={m['admission_rate']:.2%} moves/100d={m['moves_per_100_patient_days']:.3f} "
              f"fallbacks={m['fallback_count']:.3f}",flush=True)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage",choices=("freeze",*SPECS))
    parser.add_argument("--workers",type=int,default=4)
    args = parser.parse_args()
    pool,design,protocol = freeze()
    print(f"Fresh clinical profiles {len(pool)}, frozen primary {PRIMARY}",flush=True)
    if args.stage!="freeze":
        run_stage(pool,design,protocol,args.stage,args.workers)


if __name__=="__main__":
    main()
