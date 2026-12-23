"""Exact solver audit on fresh states, paired timings and rolling execution."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from math import ceil
from statistics import mean, median
from time import perf_counter
from pathlib import Path

import numpy as np

from evaluation import check_assignment, evaluate_trace, score_at, simulate, state_rows
from pressure_exact import PressureGuardedPolicy as ExactPolicy
from pressure_model import PressureGuardedPolicy as ReferencePolicy
from run_pressure_confirmation import OUT, PRIMARY, freeze, sha
from run_stability_benchmark import CONFIGS, HIGH, group, make_scenario, pressure_for, trajectory, summarize, save, load
from stability_model import priority_cutoff, locked_min_mismatch
from verify_experiment import direct_totals
from verify_stability_benchmark import paired_stats, require
from verify_pressure_confirmation import direct_difference


MODES = (PRIMARY,"pressure_90")
EXACT_NAME = "pressure_queue_exact"


def restored(result):
    return {r["id"]:{**r["scenario"],"zones":{int(b):g for b,g in r["scenario"]["zones"].items()}} for r in result["scenarios"]}


def state_sequence(s, run, design):
    previous = dict(s["initial"])
    admitted = {p:0 for p in previous}
    occupied = regret = 0
    for step in run["trace"]:
        t = step["t"]
        previous = {p:b for p,b in previous.items() if p not in step["departures"]}
        rows = state_rows(s,t,previous,admitted)
        for r in rows:
            p = r["pid"]
            spent = t-admitted[p] if p in previous else 0
            r["remaining_est_steps"] = design["forecast"][group(s["patients"][p]["scores"][0])][spent]
        yield t,rows,previous,occupied,regret,step
        occupied = step["guard"]["cumulative_occupied"]
        regret = step["guard"]["cumulative_regret"]
        admitted.update({p:t for p in step["new"]})
        previous = step["assignment"]


def solve(policy_type,mode,s,design,rows,previous,occupied,regret):
    policy = policy_type(CONFIGS["budget_010"],pressure_for(s,design),mode)
    policy.total_occupied = occupied
    policy.total_regret = regret
    start = perf_counter()
    assignment = policy(rows,s["zones"],previous,s["move_budget"])
    seconds = perf_counter()-start
    f = check_assignment(rows,s["zones"],previous,s["move_budget"],assignment)
    return assignment,f,policy.last_audit,getattr(policy,"last_stats",None),seconds


def equal_objectives(a,f,guard,reference):
    require([f[i] for i in (0,1,4,5)]==[reference["f"][i] for i in (0,1,4,5)],"Grouped solver changed an objective")
    require(guard==reference["guard"],"Grouped solver changed the exact reference or matching budget")
    return a==reference["assignment"]


def replay(result,design):
    scenarios = restored(result)
    counts = Counter()
    paths = Counter()
    for run in result["runs"]:
        mode = run["method"]
        if mode not in MODES:
            continue
        s = scenarios[run["scenario"]]
        for _,rows,previous,occupied,regret,step in state_sequence(s,run,design):
            assignment,f,guard,stats,seconds = solve(ExactPolicy,mode,s,design,rows,previous,occupied,regret)
            matches = equal_objectives(assignment,f,guard,step)
            counts["states"] += 1
            counts["equal_full_objective_and_audit"] += 1
            counts["identical_assignments"] += int(matches)
            paths[stats["path"]] += 1
        if counts["states"]%960==0:
            print(f"Exact replay {counts['states']} identical objective states",flush=True)
    return dict(counts,paths=dict(paths))


def timings(result,design,pool):
    scenarios = restored(result)
    # Predetermined seeds and periods, independent of objective outcomes.
    seeds = sorted({s["seed"] for s in scenarios.values()})[:3]
    periods = {0,15,30,45,59}
    cases = []
    stress_failures = []
    for run in result["runs"]:
        if run["method"]!=PRIMARY:
            continue
        s = scenarios[run["scenario"]]
        if s["seed"] not in seeds:
            continue
        for t,rows,previous,occupied,regret,step in state_sequence(s,run,design):
            if t in periods:
                cases.append((run["scenario"],s,t,rows,previous,occupied,regret,step))
    # Larger rolling stress snapshots. The policy and forecast are identical;
    # these four extra trajectories are algorithm stress cases only.
    for beds in (120,160):
        for level in ("high","surge"):
            s = make_scenario(pool,design,seed=70701,beds=beds,level=level)
            run = trajectory(s,PRIMARY,design)
            if run["metrics"]["fallback_count"]:
                stress_failures.append(dict(beds=beds,level=level,fallbacks=run["metrics"]["fallback_count"]))
                continue
            for t,rows,previous,occupied,regret,step in state_sequence(s,run,design):
                if t in periods:
                    cases.append((f"scale-{beds}-{level}",s,t,rows,previous,occupied,regret,step))
    output = []
    for index,(sid,s,t,rows,previous,occupied,regret,reference) in enumerate(cases):
        measurements = []
        for rep in range(3):
            order = [("original",ReferencePolicy),("grouped",ExactPolicy)]
            if (index+rep)%2:
                order.reverse()
            recorded = {}
            for label,policy in order:
                a,f,guard,stats,seconds = solve(policy,PRIMARY,s,design,rows,previous,occupied,regret)
                equal_objectives(a,f,guard,reference)
                recorded[label] = dict(seconds=seconds,stats=stats)
            measurements.append(recorded)
        output.append(dict(scenario=sid,beds=len(s["zones"]),patients=len(rows),t=t,
                           max_moves=s["move_budget"],results=measurements))
        if (index+1)%20==0:
            print(f"Paired timings {index+1}/{len(cases)}",flush=True)
    summary = {}
    for beds in sorted({c["beds"] for c in output}):
        group_cases = [c for c in output if c["beds"]==beds]
        ref = [median(r["original"]["seconds"] for r in c["results"]) for c in group_cases]
        exact = [median(r["grouped"]["seconds"] for r in c["results"]) for c in group_cases]
        summary[str(beds)] = dict(states=len(group_cases),original_median_ms=1000*median(ref),grouped_median_ms=1000*median(exact),
                                  median_paired_speedup=median(a/b for a,b in zip(ref,exact)),
                                  slower_grouped_states=sum(b>a for a,b in zip(ref,exact)),
                                  paths=dict(Counter(c["results"][0]["grouped"]["stats"]["path"] for c in group_cases)),
                                  median_classes=median(c["results"][0]["grouped"]["stats"]["groups"] for c in group_cases))
    return dict(cases=output,summary=summary,repetitions=3,unresolved_stress_trajectories=stress_failures)


def exact_trajectory(job):
    sid,s,design = job
    policy = ExactPolicy(CONFIGS["budget_010"],pressure_for(s,design),PRIMARY)
    admitted = {p:0 for p in s["initial"]}
    audits = []
    paths = Counter()
    tick = 0

    def decide(rows,zones,previous,M):
        nonlocal tick
        for r in rows:
            p = r["pid"]
            spent = tick-admitted[p] if p in previous else 0
            r["remaining_est_steps"] = design["forecast"][group(s["patients"][p]["scores"][0])][spent]
        assignment = policy(rows,zones,previous,M)
        _,_,_,best = priority_cutoff(rows,zones,previous)
        f = check_assignment(rows,zones,previous,M,assignment)
        require(f[1]==best,"Exact rolling priority mismatch")
        audits.append(dict(policy.last_audit))
        paths[policy.last_stats["path"]] += 1
        for p in set(assignment)-set(previous):
            admitted[p] = tick
        tick += 1
        return assignment

    r = simulate(s,decide,s["move_budget"],HIGH)
    require(r["metrics"]["fallback_count"]==0 and len(audits)==s["horizon"],"Exact rolling policy fallback")
    prev = dict(s["initial"])
    moves = Counter()
    high_moves = 0
    for t,step in enumerate(r["trace"]):
        step["guard"] = audits[t]
        step["priority_loss"] = 0
        changed = [p for p,b in prev.items() if p in step["assignment"] and step["assignment"][p]!=b]
        moves.update(changed)
        high_moves += sum(score_at(s["patients"][p],t)>=HIGH for p in changed)
        prev = step["assignment"]
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moves.values()),high_score_moves=high_moves,priority_loss_steps=0)
    evaluate_trace(s,r["trace"],s["move_budget"],HIGH)
    return dict(scenario=sid,method=EXACT_NAME,paths=dict(paths),**r)


def rolling(result,design,workers):
    scenarios = restored(result)
    runs = []
    jobs = [(sid,s,design) for sid,s in scenarios.items()]
    with ProcessPoolExecutor(max_workers=workers) as executor:
        for index,future in enumerate(as_completed([executor.submit(exact_trajectory,job) for job in jobs]),1):
            runs.append(future.result())
            if index%12==0:
                print(f"Grouped rolling {index}/{len(jobs)}",flush=True)
    base = {r["scenario"]:r for r in result["runs"] if r["method"]==PRIMARY}
    equal = sum(all(a["assignment"]==b["assignment"] for a,b in zip(r["trace"],base[r["scenario"]]["trace"])) for r in runs)
    # Rebuild the newly executed states independently. A fixed subset is
    # resolved again with the original solver on the grouped policy's own
    # state, since objective ties can change the rolling trajectory.
    checks = Counter()
    for r in sorted(runs,key=lambda item:item["scenario"]):
        s = scenarios[r["scenario"]]
        direct_totals(s,r["trace"],r["metrics"],HIGH)
        pressure = pressure_for(s,design)
        for t,rows,previous,occupied,regret,step in state_sequence(s,r,design):
            a = step["guard"]
            k,req,elig,best = priority_cutoff(rows,s["zones"],previous)
            d0 = locked_min_mismatch(rows,s["zones"],previous,k,req,elig)
            n=step["f"][0]
            limit=(occupied+n)//100
            protected=len(rows)>len(s["zones"])
            allowance=0 if protected else min(limit-regret,ceil(.025*n))
            delta=step["f"][4]-a["minimum_mismatch"]
            by_id={p["pid"]:p for p in rows}
            h=sum(by_id[p]["remaining_est_steps"]*(100+pressure[s["zones"][b]]) for p,b in step["assignment"].items() if by_id[p]["zone"]!=s["zones"][b])
            require(a["priority_optimum"]==best==step["f"][1] and a["locked_mismatch"]==d0 and a["pressure_protected"]==protected,
                    "Independent rolling reference or pressure mismatch")
            require(a["forecast_cost"]==h and a["allowance"]==allowance and a["mismatch_upper"]==min(d0,a["minimum_mismatch"]+allowance),"Independent rolling exposure or budget mismatch")
            require(0<=delta<=allowance and step["f"][4]<=d0 and regret+delta<=limit and a["cumulative_regret"]==regret+delta and a["cumulative_occupied"]==occupied+n,"Independent rolling cumulative guard mismatch")
            if checks["states"]%113==0:
                assignment,f,guard,_,_=solve(ReferencePolicy,PRIMARY,s,design,rows,previous,occupied,regret)
                equal_objectives(assignment,f,guard,step)
                checks["same_state_cp_references"]+=1
            checks["states"]+=1
    # Independent exact solver can choose another equally optimal assignment.
    # Such ties legitimately alter later state; report actual trajectory metrics.
    combined = dict(methods=[*result["methods"],EXACT_NAME],runs=result["runs"]+runs,summary=summarize(result["runs"]+runs))
    stats = paired_stats(combined,scenarios,EXACT_NAME)
    return dict(runs=runs,summary=summarize(runs),identical_complete_trajectories=equal,paths=dict(sum((Counter(r["paths"]) for r in runs),Counter())),independent_checks=dict(checks),
                against_original_model=stats["comparisons_to_current"][EXACT_NAME],against_cp_pressure=direct_difference(stats,EXACT_NAME,PRIMARY),
                acceptance=stats["acceptance"],decisions=sum(len(r["trace"]) for r in runs))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage",choices=("replay","timing","rolling","all"),default="all",nargs="?")
    parser.add_argument("--workers",type=int,default=4)
    args = parser.parse_args()
    pool,design,_ = freeze()
    results = load(OUT/"confirmation.json")
    provenance = dict(confirmation_sha256=sha(OUT/"confirmation.json"),solver_sha256=sha(Path(__file__).with_name("pressure_exact.py")))
    if args.stage in ("replay","all"):
        replayed = replay(results,design)
        # Also verify the queue and 90% gate states under proportional capacities.
        sensitivity = replay(load(OUT/"capacity_sensitivity.json"),design)
        save(OUT/"exact_replay.json",dict(status="passed",confirmation=replayed,capacity_sensitivity=sensitivity,**provenance))
    if args.stage in ("timing","all"):
        save(OUT/"exact_timing.json",dict(status="passed",**timings(results,design,pool),**provenance))
    if args.stage in ("rolling","all"):
        save(OUT/"exact_rolling.json",dict(status="passed",**rolling(results,design,args.workers),**provenance))


if __name__=="__main__":
    main()
