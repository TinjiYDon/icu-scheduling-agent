"""Reproducible, local small-scale literature-adapted ICU benchmark."""
from __future__ import annotations

import argparse
from functools import partial
import hashlib
import json
from pathlib import Path
import statistics
import sys
from time import perf_counter

import numpy as np

from evaluation import (check_assignment, check_microcase, evaluate_trace, greedy_policy,
                        load_profiles, make_scenario, scenario_digest, simulate)
from exact import improved_policy, jump_front, lex_policy, sorted_front, _solve, _key
from oreilly import oreilly_policy
from vancroonenburg import icu_policy
from wan import wan_front
from research_model import solve_front

REPO=Path(__file__).resolve().parents[2]
WORKSPACE=REPO.parent
OUT=WORKSPACE/"output"/"icu_literature_benchmark"
DEV=WORKSPACE/"output"/"icu_case_30_20_20261112"/"mixed_cohort.json"
TEST=WORKSPACE/"output"/"icu_compression_benchmark"/"expanded_cohort.json"
OLD=WORKSPACE/"output"/"icu_research_comparisons"/"research_results.json"
M=2
DEV_SEEDS=(101,202,303)
TEST_SEEDS=(501,502,503,504,505,506,507,508)
FOLLOWUP_SEEDS=(601,602,603,604)
LEVELS=("low","medium","high")
BASELINES=("fcfs","score_greedy","fixed_weighted","oreilly","vancroonenburg","current","wan_adapt")
METRICS=("weighted_wait_h_per_applicant","mean_wait_h","p90_wait_h","high_mean_wait_h",
         "high_p90_wait_h","high_6h_rate","admission_rate","matching_rate","moves",
         "moves_per_100_patient_days","occupancy","mean_decision_ms","fallback_count")


def save(path,value):
    temporary=path.with_suffix(path.suffix+".tmp")
    temporary.write_text(json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False),encoding="utf-8")
    temporary.replace(path)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def threshold(profiles):
    return int(np.quantile([p["scores"][0] for p in profiles],.75,method="higher"))


def fixed_weighted(rows,zones,previous,max_moves):
    result=_solve(sorted(rows,key=lambda r:r["rank"]),zones,previous,max_moves,costs=(100,100))
    if result["status"]!="OPTIMAL":
        raise RuntimeError(f"Fixed weighted solver: {result['status']}")
    return result["assignment"]


def make_policy(name,scenario,configs):
    if name=="fcfs":
        return partial(greedy_policy,by_score=False)
    if name=="score_greedy":
        return greedy_policy
    if name=="fixed_weighted":
        return fixed_weighted
    if name=="oreilly":
        return oreilly_policy
    if name=="vancroonenburg":
        return icu_policy
    if name=="current":
        return lex_policy
    if name=="wan_adapt":
        ticks=iter(range(scenario["horizon"]))
        def policy(rows,zones,previous,max_moves):
            seed=scenario["seed"]*137+next(ticks)
            return wan_front(rows,zones,previous,max_moves,seed=seed,time_limit=.15,
                             population=50,generations=100,variant="wan")["selected"]["assignment"]
        return policy
    config=configs[name]
    if "transfer_cost_steps" in config:
        return partial(icu_policy,**config)
    return partial(improved_policy,**config)


def run_scenarios(profiles,seeds,beds,names,configs,high_threshold,stage):
    scenarios=[]
    runs=[]
    start=perf_counter()
    for level in LEVELS:
        for seed in seeds:
            scenario=make_scenario(profiles,seed,level,beds=beds)
            sid=f"{level}-{seed}-{beds}"
            scenarios.append(dict(id=sid,sha256=scenario_digest(scenario),scenario=scenario))
            for name in names:
                result=simulate(scenario,make_policy(name,scenario,configs),M,high_threshold)
                if result["metrics"]["fallback_count"]:
                    print(f"WARNING {stage} {sid} {name} fallbacks={result['metrics']['fallback_count']}",flush=True)
                runs.append(dict(scenario=sid,method=name,**result))
            print(f"{stage}: {sid}, {len(names)} policies, elapsed {perf_counter()-start:.1f}s",flush=True)
    return dict(stage=stage,scenarios=scenarios,runs=runs,configs=configs,high_threshold=high_threshold,
                beds=beds,move_budget=M,step_hours=2,source="30 profiles development" if beds==10 else "60 distinct expanded profiles held out from development",
                scenario_design="Synthetic arrivals and service durations, 7 observed relative score snapshots with carry-forward; initial half capacity; no subject repeated within scenario. Estimated service = 4 + first score//3 steps; realized = estimate + uniform integer noise [-2,2]. Scores and profile labels are from MIMIC case extracts; no clinical outcomes.",
                runtime_seconds=perf_counter()-start)


def summarize(result):
    groups={}
    for item in result["runs"]:
        groups.setdefault(item["method"],[]).append(item["metrics"])
    summary={}
    for name,records in groups.items():
        row={metric:statistics.mean(v[metric] for v in records if v[metric] is not None)
             if any(v[metric] is not None for v in records) else None for metric in METRICS}
        for pref in ("equal","waiting","matching","stability"):
            row["score_"+pref]=statistics.mean(r["composite"][pref] for r in records)
        row["n_runs"]=len(records)
        summary[name]=row
    return summary


def print_summary(summary):
    for name,m in summary.items():
        print(f"{name:25s} Wwait={m['weighted_wait_h_per_applicant']:.3f} high={m['high_mean_wait_h']:.3f} "
              f"admit={100*m['admission_rate']:.1f}% match={100*m['matching_rate']:.1f}% "
              f"moves={m['moves']:.2f} score={m['score_equal']:.2f}")


def stage_pilot(dev,high):
    result=run_scenarios(dev,DEV_SEEDS,10,BASELINES,{},high,"pilot")
    result["summary"]=summarize(result)
    save(OUT/"pilot.json",result)
    print_summary(result["summary"])


def stage_calibrate(dev,high):
    pilot=load(OUT/"pilot.json")
    configs={"age_250_d100":{"beta":250,"delta_per_bed":100},
             "age_500_d100":{"beta":500,"delta_per_bed":100},
             "age_1000_d100":{"beta":1000,"delta_per_bed":100},
             "age_500_d200":{"beta":500,"delta_per_bed":200},
             "duration":{"beta":0,"duration":True},
             "age_duration":{"beta":500,"delta_per_bed":100,"duration":True},
             "stable_1":{"movement_cost":1},
             "stable_2":{"movement_cost":2},
             "age_stable":{"beta":500,"delta_per_bed":100,"movement_cost":1},
             "duration_stable":{"duration":True,"movement_cost":4},
             "vancroonenburg_12":{"transfer_cost_steps":12},
             "vancroonenburg_4":{"transfer_cost_steps":4}}
    result=run_scenarios(dev,DEV_SEEDS,10,tuple(configs),configs,high,"calibration")
    for a,b in zip(pilot["scenarios"],result["scenarios"]):
        if a["sha256"]!=b["sha256"]:
            raise AssertionError("Calibration scenarios differ from pilot")
    result["summary"]=summarize(result)
    baseline=pilot["summary"]["current"]
    candidates={n:m for n,m in result["summary"].items() if not n.startswith("vancroonenburg_")}
    # Freeze selection on development only: preserve high-priority waiting and admissions
    # within small engineering margins, choose lowest priority-weighted waiting and then mismatch.
    qualified={n:m for n,m in candidates.items() if m["high_mean_wait_h"]<=baseline["high_mean_wait_h"]+.5
               and m["admission_rate"]>=baseline["admission_rate"]-.02 and m["fallback_count"]==0}
    if qualified:
        chosen=min(qualified,key=lambda n:(qualified[n]["weighted_wait_h_per_applicant"],-qualified[n]["matching_rate"],n))
    else:
        chosen=min(candidates,key=lambda n:(candidates[n]["weighted_wait_h_per_applicant"],n))
    # A second, predeclared pilot-driven stability selection limits the loss of
    # priority and matching quality, then minimizes transfers. Held-out data
    # cannot be used to choose either candidate.
    balanced={n:m for n,m in qualified.items()
              if m["weighted_wait_h_per_applicant"]<=baseline["weighted_wait_h_per_applicant"]+.1
              and m["matching_rate"]>=baseline["matching_rate"]-.05}
    balance_choice=min(balanced,key=lambda n:(balanced[n]["moves"],balanced[n]["weighted_wait_h_per_applicant"],n)) if balanced else None
    # Always carry a candidate into the held-out ablation; its merits remain empirical.
    vmatches={n:m for n,m in result["summary"].items() if n.startswith("vancroonenburg_")}
    vmatches["vancroonenburg"]=pilot["summary"]["vancroonenburg"]
    vchosen=min(vmatches,key=lambda n:(vmatches[n]["weighted_wait_h_per_applicant"],-vmatches[n]["matching_rate"],n))
    result["selection"]={"chosen_model":chosen,"qualified":list(qualified),"chosen_config":configs[chosen],
                         "rule":"On development only, high-priority truncated mean <= current+0.5h, admission >= current-0.02, zero fallback, then lowest weighted wait then highest matching. If no candidate qualifies, exploratory minimum weighted wait is still evaluated and marked.",
                         "qualified_selection":bool(qualified),"balanced_model":balance_choice,"balanced_qualified":list(balanced),
                         "balance_rule":"Among wait/admission qualified development candidates, weighted wait <= current+0.1 h, matching >= current-0.05, then minimize moves and weighted waiting; no choice if no candidate passes.",
                         "vancroonenburg_selected":vchosen,
                         "vancroonenburg_rule":"Lowest development weighted wait then highest matching among transfer cost 132/12/4."}
    save(OUT/"calibration.json",result)
    print_summary(result["summary"])
    print("Frozen selection:",result["selection"],flush=True)


def stage_test(test,high):
    cal=load(OUT/"calibration.json")
    configs=cal["configs"]
    chosen=cal["selection"]["chosen_model"]
    vchosen=cal["selection"]["vancroonenburg_selected"]
    names=list(BASELINES)
    for name in (vchosen,chosen,cal["selection"]["balanced_model"],"duration","age_500_d100","stable_1"):
        if name and name not in names:
            names.append(name)
    result=run_scenarios(test,TEST_SEEDS,20,names,configs,high,"held_out")
    result["selection"]=cal["selection"]
    result["summary"]=summarize(result)
    save(OUT/"held_out.json",result)
    print_summary(result["summary"])


def stage_followup(test,high):
    """Exploratory second simulation, after looking at the initial held-out results.

    Fresh event seeds, same 60-profile clinical attribute pool. Never used to
    replace the original held-out result or labeled an independent patient set.
    """
    cal=load(OUT/"calibration.json")
    configs=dict(cal["configs"])
    configs.update({"stable_half":{"movement_cost":1,"matching_scale":2},
                    "strict_age":{"beta":1000,"delta_per_bed":0},
                    "age_stable_half":{"beta":1000,"delta_per_bed":0,"movement_cost":1,"matching_scale":2},
                    "short_stay_tie":{"prefer_short_stay":True},
                    "short_stay_stable_half":{"prefer_short_stay":True,"movement_cost":1,"matching_scale":2}})
    names=("current","score_greedy","oreilly","vancroonenburg_4","wan_adapt","stable_1",
           "stable_half","strict_age","age_stable_half","short_stay_tie","short_stay_stable_half")
    result=run_scenarios(test,FOLLOWUP_SEEDS,20,names,configs,high,"followup_exploratory")
    result["design_reason"]="The initial held-out age candidates did not reduce weighted wait, and full lexicographic matching moved patients frequently. Explore strict raw priority, half-unit movement penalty, and shortest estimated stay among equal priority choices (Wan-inspired tie), using fresh external event seeds in the same profile pool. All five new variants reported; no confirmatory selection."
    result["summary"]=summarize(result)
    save(OUT/"followup.json",result)
    print_summary(result["summary"])


def normalize_front(front,n,beds,M):
    # Shared theoretical scales. Direction: all higher-is-better for the HV code.
    occupied=min(n,beds)
    arr=[]
    for row in front:
        f=row["f"]
        v=[(f[1]-1000*occupied)/(1200*occupied) if occupied else 1.,1-f[4]/beds if beds else 1.]
        if M:
            v.append(1-f[5]/M)
        arr.append(v)
    return np.array(arr)


def front_quality(answer,reference,rows,zones,M):
    # Import the existing exact hypervolume implementation.
    sys.path.insert(0,str(REPO))
    from domain.optimizer.pareto_decision import hypervolume
    points=answer["front"]
    for sol in points:
        actual=check_assignment(rows,zones,answer["previous_for_audit"],M,sol["assignment"])
        if actual!=sol["f"]:
            raise AssertionError("Front point failed independent objective check")
    actual_keys={_key(s) for s in points}
    reference_keys={_key(s) for s in reference["front"]}
    coverage=len(actual_keys&reference_keys)/len(reference_keys)
    a=normalize_front(points,len(rows),len(zones),M)
    b=normalize_front(reference["front"],len(rows),len(zones),M)
    ref=[-.1]*a.shape[1]
    hv=hypervolume(a,ref)
    refhv=hypervolume(b,ref)
    # Maximization counterpart of IGD+: positive shortfall of the candidate vs target.
    distance=float(np.mean([np.min(np.linalg.norm(np.maximum(target-a,0),axis=1)) for target in b]))
    if hv>refhv+1e-8:
        raise AssertionError("Approximate front exceeds certified exact hypervolume")
    return dict(points=len(actual_keys),reference_points=len(reference_keys),coverage=coverage,
                hv_ratio=hv/refhv if refhv else None,igd_plus=distance,complete=bool(answer.get("complete",False)),
                exact_vectors=actual_keys==reference_keys,returned_vectors=[list(k) for k in sorted(actual_keys)],
                runtime_seconds=answer["runtime_seconds"],subproblems=answer.get("subproblems"),
                evaluations=answer.get("evaluations"),over_budget=answer.get("over_budget",False))


def stage_algorithm(dev,test):
    prior=load(OLD)
    zones={int(k):v for k,v in prior["bed_zones"].items()}
    cases=[("static30",prior["static"]["rows"],zones,{},0)]
    for step in prior["move_sensitivity"]:
        cases.append((f"T{step['hour']}_M2",step["rows"],zones,step["previous"],2))
    # Larger static stress case using all 60 expanded profiles plus 30 original.
    large_rows=[dict(pid=f"X{i:03d}",rank=i,zone=p["zone"],score=p["scores"][0],W=1000+100*p["scores"][0])
                for i,p in enumerate(dev+test)]
    large_zones={i+1:z for i,z in enumerate([g for g in sorted(set(zones.values())) for _ in range(9)])}
    cases.append(("static90",large_rows,large_zones,{},0))
    output=[]
    for label,rows,bedzones,prev,budget in cases:
        reference=solve_front(rows,bedzones,prev,budget)
        entries=[]
        for rep in range(3):
            # Alternate execution order in the paired timing runs.
            methods=[("full_cp",lambda:solve_front(rows,bedzones,prev,budget)),
                     ("jump_cp",lambda:jump_front(rows,bedzones,prev,budget)),
                     ("group_exact",lambda:sorted_front(rows,bedzones,prev,budget))]
            if rep%2:
                methods.reverse()
            for name,func in methods:
                started=perf_counter()
                answer=func()
                answer["runtime_seconds"]=perf_counter()-started
                if name=="full_cp":
                    answer["subproblems"]=len(answer["grid"])
                answer["previous_for_audit"]=prev
                q=front_quality(answer,reference,rows,bedzones,budget)
                if not q["exact_vectors"] or not q["complete"]:
                    raise AssertionError(f"Exact methods differ on {label}")
                entries.append(dict(method=name,seed=rep,task="full_front",**q))
            for variant in ("standard","wan"):
                for limit in (.15,.5):
                    answer=wan_front(rows,bedzones,prev,budget,seed=rep,time_limit=limit,
                                     population=100,generations=200,variant=variant)
                    answer["previous_for_audit"]=prev
                    entries.append(dict(method="nsga_"+variant,seed=rep,task="bounded_front",time_limit=limit,
                                        **front_quality(answer,reference,rows,bedzones,budget)))
            for limit in (.15,.5):
                answer=jump_front(rows,bedzones,prev,budget,time_limit=limit)
                answer["previous_for_audit"]=prev
                q=front_quality(answer,reference,rows,bedzones,budget)
                q["over_budget"]=answer["runtime_seconds"]>limit
                entries.append(dict(method="jump_cp",seed=rep,task="bounded_front",time_limit=limit,**q))
        output.append(dict(case=label,patients=len(rows),beds=len(bedzones),M=budget,
                           reference_vectors=[list(_key(s)) for s in reference["front"]],results=entries))
        print(f"algorithm: {label}, exact front {len(reference['front'])}, {len(entries)} measurements",flush=True)
    save(OUT/"algorithm_comparison.json",dict(cases=output,normalization="common physical bounds, HV reference -0.1 in every active maximization axis",repetitions=3))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=("pilot","calibrate","test","algorithm","followup"))
    args=parser.parse_args()
    OUT.mkdir(exist_ok=True)
    check_microcase()
    dev=load_profiles(DEV,True)
    test=load_profiles(TEST,False)
    high=threshold(dev)
    print(f"Development profiles={len(dev)}, held-out profiles={len(test)}, frozen high-priority threshold={high}",flush=True)
    if args.stage=="pilot":
        stage_pilot(dev,high)
    elif args.stage=="calibrate":
        stage_calibrate(dev,high)
    elif args.stage=="test":
        stage_test(test,high)
    elif args.stage=="algorithm":
        stage_algorithm(dev,test)
    else:
        stage_followup(test,high)


if __name__=="__main__":
    main()
