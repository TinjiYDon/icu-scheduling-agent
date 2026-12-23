"""Independent post-run checks of source hashes, trajectory totals and exact fronts."""
from __future__ import annotations

from copy import deepcopy
from itertools import combinations, permutations
import hashlib
import math
import random
from statistics import mean

from evaluation import evaluate_trace, scenario_digest, score_at, state_rows, make_scenario
from exact import sorted_front, jump_front
from run_experiment import DEV, TEST, OLD, OUT, load, save, summarize, threshold, load_profiles
from research_model import evaluate, _key


def require(condition,message):
    if not condition:
        raise AssertionError(message)


def close(a,b):
    if a is None or b is None:
        require(a==b,f"Undefined metric disagrees: {a}, {b}")
    else:
        require(math.isclose(a,b,rel_tol=1e-9,abs_tol=1e-9),f"Metrics differ: {a}, {b}")


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def restore_scenario(item):
    scenario=item["scenario"]
    scenario["zones"]={int(k):v for k,v in scenario["zones"].items()}
    require(scenario_digest(scenario)==item["sha256"],"Scenario hash mismatch")
    return scenario


def direct_totals(scenario,trace,metrics,high_threshold):
    """Compute independent individual waiting intervals and actual-bed occupancy/movement."""
    patients=scenario["patients"]
    zones=scenario["zones"]
    horizon=scenario["horizon"]
    dt=scenario["step_hours"]
    first={}
    prev=scenario["initial"]
    total_mismatch=0
    total_occupied=0
    total_moves=0
    for step in trace:
        current=step["assignment"]
        for pid in current:
            first.setdefault(pid,step["t"])
        total_mismatch+=sum(zones[b]!=patients[p]["zone"] for p,b in current.items())*dt
        total_occupied+=len(current)*dt
        total_moves+=sum(prev[p]!=current[p] for p in set(prev)&set(current))
        prev=current
    new={p for p in patients if not patients[p]["incumbent"]}
    for p in new:
        require(first.get(p,horizon)>=patients[p]["arrival"],"Admission before visible request")
    waited={p:(first.get(p,horizon)-patients[p]["arrival"])*dt for p in new}
    weighted=sum(dt*sum(1+score_at(patients[p],t)/10 for t in range(patients[p]["arrival"],first.get(p,horizon)))
                 for p in new)
    close(weighted/len(new),metrics["weighted_wait_h_per_applicant"])
    close(mean(waited.values()),metrics["mean_wait_h"])
    close(sum(waited.values()),metrics["wait_patient_h"])
    close(len(new&set(first))/len(new),metrics["admission_rate"])
    close(total_mismatch,metrics["mismatch_patient_h"])
    close(total_occupied,metrics["occupied_patient_h"])
    close(1-total_mismatch/total_occupied,metrics["matching_rate"])
    close(total_moves,metrics["moves"])
    close(2400*total_moves/total_occupied,metrics["moves_per_100_patient_days"])
    close(total_occupied/(len(zones)*horizon*dt),metrics["occupancy"])
    highs=[p for p in new if patients[p]["scores"][0]>=high_threshold]
    close(mean(waited[p] for p in highs) if highs else None,metrics["high_mean_wait_h"])


def verify_stage(path,expected_profiles,high):
    result=load(path)
    profile_values=[(p["zone"],tuple(p["scores"])) for p in expected_profiles]
    scenarios={item["id"]:restore_scenario(item) for item in result["scenarios"]}
    profiles_count={key:profile_values.count(key) for key in set(profile_values)}
    for scenario in scenarios.values():
        regenerated=make_scenario(expected_profiles,scenario["seed"],scenario["level"],beds=len(scenario["zones"]),horizon=scenario["horizon"])
        require(scenario_digest(regenerated)==scenario_digest(scenario),"Regenerated source scenario differs")
        used={}
        for p in scenario["patients"].values():
            key=(p["zone"],tuple(p["scores"]))
            used[key]=used.get(key,0)+1
        require(all(n<=profiles_count.get(key,0) for key,n in used.items()),"Wrong source cohort or duplicate profile")
        # Change unavailable future trajectories and hidden durations, then compare
        # exactly the decision state exposed at time zero.
        current=state_rows(scenario,0,scenario["initial"],{p:0 for p in scenario["initial"]})
        altered=deepcopy(scenario)
        for row in altered["patients"].values():
            row["scores"][1:]=[12]*6
            row["service_steps"]+=99
        after=state_rows(altered,0,altered["initial"],{p:0 for p in altered["initial"]})
        require(current==after,"Decision state depends on hidden future information")
    require(result["high_threshold"]==high,"Threshold changed across experiment stages")
    seen=set()
    steps=0
    fallback_count=0
    for run in result["runs"]:
        pair=(run["scenario"],run["method"])
        require(pair not in seen,"Duplicate method/scenario")
        seen.add(pair)
        scenario=scenarios[run["scenario"]]
        regenerated=evaluate_trace(scenario,run["trace"],result["move_budget"],high)
        for key,value in regenerated.items():
            if isinstance(value,(int,float)) or value is None:
                close(value,run["metrics"][key])
            elif isinstance(value,dict):
                for sub,v in value.items():
                    close(v,run["metrics"][key][sub])
            else:
                require(value==run["metrics"][key],"Composite components disagree")
        direct_totals(scenario,run["trace"],regenerated,high)
        steps+=len(run["trace"])
        fallback_count+=regenerated["fallback_count"]
    methods={method for _,method in seen}
    require(len(seen)==len(scenarios)*len(methods),"Incomplete scenario/method grid")
    recomputed=summarize(result)
    for name,metrics in recomputed.items():
        for k,v in metrics.items():
            close(v,result["summary"][name][k])
    return dict(scenarios=len(scenarios),methods=len(methods),runs=len(seen),decision_steps=steps,
                fallback_count=fallback_count,metric_recomputation=True,future_information_test=True,
                source_scenarios_regenerated=True,all_constraints_passed=True)


def brute_front(rows,zones,previous,M):
    ids=[r["pid"] for r in rows]
    n=min(len(ids),len(zones))
    vectors=set()
    for chosen in combinations(ids,n):
        if not set(previous)<=set(chosen):
            continue
        for beds in permutations(zones,n):
            assignment=dict(zip(chosen,beds))
            f=evaluate(rows,zones,assignment,previous)
            if f[5]<=M:
                vectors.add((-f[1],f[4],f[5]))
    return {v for v in vectors if not any(u!=v and all(a<=b for a,b in zip(u,v)) for u in vectors)}


def verify_exact_random():
    rng=random.Random(1401)
    for i in range(240):
        n=rng.randrange(7)
        b=rng.randrange(5)
        zones={j:rng.choice(("A","B","C")) for j in range(b)}
        rows=[]
        for p in range(n):
            score=rng.randrange(5)
            rows.append(dict(pid=str(p),zone=rng.choice(("A","B","C","U")),score=score,W=1000+100*score))
        old=rng.randint(0,min(n,b))
        previous=dict(zip((r["pid"] for r in rng.sample(rows,old)),rng.sample(list(zones),old)))
        M=rng.randrange(3)
        expected=brute_front(rows,zones,previous,M)
        actual={_key(s) for s in sorted_front(rows,zones,previous,M)["front"]}
        require(expected==actual,f"Prefix solver disagrees with brute force at random case {i}")
        if i<18:
            answer=jump_front(rows,zones,previous,M)
            require(answer["complete"] and expected=={_key(s) for s in answer["front"]},"Jump mismatch")
    return dict(sorted_cases=240,jump_cases=18,brute_force=True)


def verify_solver_results():
    result=load(OUT/"algorithm_comparison.json")
    historical=load(OLD)
    original={"static30":historical["static"]["methods"]["pareto"]}
    for state in historical["move_sensitivity"]:
        original[f"T{state['hour']}_M2"]=state["comparisons"]["2"]
    for case in result["cases"]:
        ref={tuple(v) for v in case["reference_vectors"]}
        if case["case"] in original:
            expected={_key(s) for s in original[case["case"]]["front"]}
            require(ref==expected,"Stored full-front reference differs from historical reference")
        for row in case["results"]:
            actual={tuple(v) for v in row["returned_vectors"]}
            close(len(ref&actual)/len(ref),row["coverage"])
            require((actual==ref)==row["exact_vectors"],"Coverage inconsistency")
            require(row["hv_ratio"]<=1+1e-8 and row["igd_plus"]>=0,"Invalid front metric")
            if row["task"]=="full_front":
                require(row["complete"] and actual==ref,"Unproved or incorrect full front")
    return dict(cases=len(result["cases"]),records=sum(len(c["results"]) for c in result["cases"]),
                historical_reference_checks=len(original),all_full_fronts_equal=True)


def verify_originals():
    o=load(OUT/"oreilly_original.json")
    for run in o["results"]:
        totals=run["replicate_totals"]
        require(len(totals)==o["repeats"],"O'Reilly simulation repeats mismatch")
        costs=[(0.2*r[0]+1.1*r[2])/o["days"] for r in totals]
        close(mean(costs),run["cost"]["mean"])
        require(all(r[2]<=run["max_transfers"]*o["days"] for r in totals),"O'Reilly budget totals mismatch")
    v=load(OUT/"vancroonenburg_original.json")
    for run in v["runs"]:
        close(sum(d["realized_cost_tenths"] for d in run["decisions"])/10,run["realized_cost"])
        close(sum(d["moves"] for d in run["decisions"]),run["moves"])
    require(all(x["solver_objective"]==x["brute_force_objective"] for x in v["hand_checks"]),"V model hand case differs")
    w=load(OUT/"wan_original.json")
    require(w["microcase"]["hand_check"] and w["microcase"]["recovered_by_nsga2"],"Wan microcase did not pass")
    for result in w["results"]:
        for stage in ("stage1","recall"):
            require(result[stage]["verified"],"Wan phase verification failed")
    return dict(oreilly_replicates=o["repeats"]*len(o["results"]),vancroonenburg_subset_runs=len(v["runs"]),
                vancroonenburg_brute_cases=len(v["hand_checks"]),wan_synthetic_cases=len(w["results"]),
                original_totals_passed=True)


def verify_selection():
    pilot=load(OUT/"pilot.json")
    cal=load(OUT/"calibration.json")
    test=load(OUT/"held_out.json")
    followup=load(OUT/"followup.json")
    require([s["sha256"] for s in pilot["scenarios"]]==[s["sha256"] for s in cal["scenarios"]],
            "Development scenarios were not shared")
    seed_sets=[{s["scenario"]["seed"] for s in data["scenarios"]} for data in (pilot,test,followup)]
    require(not any(a&b for a,b in combinations(seed_sets,2)),"Simulation seed leakage between stages")
    base=pilot["summary"]["current"]
    candidates={n:m for n,m in cal["summary"].items() if not n.startswith("vancroonenburg_")}
    qualified={n:m for n,m in candidates.items() if m["high_mean_wait_h"]<=base["high_mean_wait_h"]+.5
               and m["admission_rate"]>=base["admission_rate"]-.02 and m["fallback_count"]==0}
    chosen=min(qualified or candidates,key=lambda n:((qualified or candidates)[n]["weighted_wait_h_per_applicant"],
                                                    -(qualified or candidates)[n]["matching_rate"],n))
    balanced={n:m for n,m in qualified.items() if m["weighted_wait_h_per_applicant"]<=base["weighted_wait_h_per_applicant"]+.1
              and m["matching_rate"]>=base["matching_rate"]-.05}
    balance=min(balanced,key=lambda n:(balanced[n]["moves"],balanced[n]["weighted_wait_h_per_applicant"],n)) if balanced else None
    require(chosen==cal["selection"]["chosen_model"] and balance==cal["selection"]["balanced_model"],"Calibration selection cannot be reproduced")
    require(cal["selection"]==test["selection"],"Test carries a different model selection")
    return dict(development_only_selection=True,seed_sets_disjoint=True,chosen=chosen,balanced=balance,
                followup_exploratory=True)


def main():
    dev=load_profiles(DEV,True)
    test=load_profiles(TEST,False)
    high=threshold(dev)
    validation={"status":"passed","source_file_sha256":{path.name:file_sha256(path) for path in (DEV,TEST,OLD)},
                "code_sha256":{p.name:file_sha256(p) for p in sorted(__import__("pathlib").Path(__file__).parent.glob("*.py"))},
                "originals":verify_originals(),"pilot":verify_stage(OUT/"pilot.json",dev,high),
                "calibration":verify_stage(OUT/"calibration.json",dev,high),
                "held_out":verify_stage(OUT/"held_out.json",test,high),
                "followup":verify_stage(OUT/"followup.json",test,high),"selection":verify_selection(),
                "random_exact":verify_exact_random(),"algorithm":verify_solver_results()}
    save(OUT/"validation.json",validation)
    print(validation)


if __name__=="__main__":
    main()
