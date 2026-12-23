"""Post-hoc exploratory pressure protection, with independent fresh event seeds."""
from __future__ import annotations

import argparse
from collections import Counter
from math import ceil
from statistics import mean

from evaluation import evaluate_trace, scenario_digest, state_rows
from run_stability_benchmark import (OUT, DEV_SEEDS, LOADS, HIGH, MARGINS,
                                     prepare, save, load, run_stage, make_scenario, summarize, pressure_for, group)
from stability_model import priority_cutoff, locked_min_mismatch
from verify_stability_benchmark import paired_stats, require, close
from verify_experiment import direct_totals


GATES = ("pressure_queue","pressure_90")
METHODS = ("current","budget_010","budget_005","lookahead_exact",*GATES)
SEEDS = tuple(range(40401,40409))


def audit(result, pool, design):
    scenarios = {}
    for item in result["scenarios"]:
        s = item["scenario"]
        s["zones"] = {int(b):g for b,g in s["zones"].items()}
        regen = make_scenario(pool,design,seed=s["seed"],beds=len(s["zones"]),level=s["level"],layout=s["layout"])
        require(scenario_digest(s)==item["sha256"]==scenario_digest(regen),"Exploratory scenario mismatch")
        scenarios[item["id"]] = s
    if result["stage"]=="pressure_development":
        seeds,beds,methods = DEV_SEEDS,[40],GATES
        original_hashes = {i["id"]:i["sha256"] for i in load(OUT/"calibration.json")["scenarios"]}
        require(original_hashes=={i["id"]:i["sha256"] for i in result["scenarios"]},"Pressure development scenarios differ from original calibration")
    else:
        seeds,beds,methods = SEEDS,[40,80],METHODS
        require(result["stage"]=="pressure_exploratory","Unexpected pressure phase")
    require(set(scenarios)=={f"equal-{b}-{level}-{seed}" for b in beds for level in LOADS for seed in seeds},"Pressure scenario grid differs from plan")
    require(tuple(result["methods"])==methods,"Pressure methods differ from plan")
    counts = Counter()
    pressure_counts = {name:Counter() for name in GATES}
    seen = set()
    for run in result["runs"]:
        sid,name = run["scenario"],run["method"]
        require((sid,name) not in seen,"Duplicate run")
        seen.add((sid,name))
        s = scenarios[sid]
        metrics = run["metrics"]
        computed = evaluate_trace(s,run["trace"],s["move_budget"],HIGH)
        for metric,value in computed.items():
            if isinstance(value,(int,float)) or value is None:
                close(value,metrics[metric])
        direct_totals(s,run["trace"],metrics,HIGH)
        require(metrics["fallback_count"]==0 and metrics["priority_loss_steps"]==0,"Exploratory model failed")
        previous = dict(s["initial"])
        admitted = {p:0 for p in previous}
        occupied = regret = 0
        for step in run["trace"]:
            t = step["t"]
            previous = {p:b for p,b in previous.items() if p not in step["departures"]}
            rows = state_rows(s,t,previous,admitted)
            k,req,elig,best = priority_cutoff(rows,s["zones"],previous)
            require(best==step["f"][1] and step["priority_loss"]==0,"Strict priority failure")
            if name in GATES:
                n = step["f"][0]
                occupied += n
                cap = occupied//100
                triggered = (len(rows)>len(s["zones"]) if name=="pressure_queue" else 10*n>=9*len(s["zones"]))
                allowance = 0 if triggered else min(cap-regret,ceil(.025*n))
                a = step["guard"]
                d0 = locked_min_mismatch(rows,s["zones"],previous,k,req,elig)
                require(a["pressure_protected"]==triggered and a["allowance"]==allowance and a["locked_mismatch"]==d0,"Pressure gate mismatch")
                delta = step["f"][4]-a["minimum_mismatch"]
                regret += delta
                require(0<=delta<=allowance and step["f"][4]<=d0 and regret<=cap and a["cumulative_regret"]==regret,"Pressure regret invalid")
                require(a["cumulative_occupied"]==occupied and a["cumulative_limit"]==cap and a["mismatch_upper"]==min(d0,a["minimum_mismatch"]+allowance),"Pressure budget accounting differs")
                pressure = pressure_for(s,design)
                expected_cost = 0
                for p,b in step["assignment"].items():
                    g = s["zones"][b]
                    if g!=s["patients"][p]["zone"]:
                        spent = t-admitted[p] if p in previous else 0
                        expected_cost += design["forecast"][group(s["patients"][p]["scores"][0])][spent]*(100+pressure[g])
                require(a["forecast_cost"]==expected_cost,"Pressure expected exposure differs")
                c = pressure_counts[name]
                c["steps"] += 1
                c["protected_steps"] += int(triggered)
                c["positive_regret_steps"] += int(delta>0)
                c["surge_steps"] += int(s["level"]=="surge")
                c["surge_protected_steps"] += int(s["level"]=="surge" and triggered)
                c["regret_patient_steps"] += delta
                c["occupied_patient_steps"] += n
            for p in step["new"]:
                admitted[p] = t
            previous = step["assignment"]
            counts["decisions"] += 1
        counts["trajectories"] += 1
    require(seen=={(sid,n) for sid in scenarios for n in result["methods"]},"Exploratory scenarios not paired")
    for name,m in summarize(result["runs"]).items():
        for k,v in m.items():
            close(v,result["summary"][name][k])
    return scenarios,dict(counts),{name:dict(v) for name,v in pressure_counts.items()}


def subset(result, scenarios, level):
    s = {sid:v for sid,v in scenarios.items() if v["level"]==level}
    r = [item for item in result["runs"] if item["scenario"] in s]
    return dict(methods=result["methods"], runs=r, summary=summarize(r)), s


def qualifies(m,b,*,min_reduction):
    return (m["matching_rate"]-b["matching_rate"]>=MARGINS["matching_rate"]
            and m["admission_rate"]-b["admission_rate"]>=MARGINS["admission_rate"]
            and m["high_mean_wait_h"]-b["high_mean_wait_h"]<=MARGINS["high_mean_wait_h"]
            and m["weighted_wait_h_per_applicant"]-b["weighted_wait_h_per_applicant"]<=MARGINS["weighted_wait_h_per_applicant"]
            and m["moves_per_100_patient_days"]<=(1-min_reduction)*b["moves_per_100_patient_days"]
            and m["fallback_count"]==0 and m["priority_loss_steps"]==0)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers",type=int,default=4)
    parser.add_argument("--audit-only",action="store_true")
    args = parser.parse_args()
    dev,test,design = prepare()
    plan = dict(reason="Primary 1% budget passed aggregate, but surge matching loss 1.304pp with ~5% move reduction. Exploratory pressure protection after observing formal results.",
                gates=list(GATES),methods=list(METHODS),seeds=list(SEEDS),beds=[40,80],loads=LOADS,
                selection="Evaluate both gates on same development scenarios. Mean original noninferiority margins and >=20% overall move-rate reduction; additionally surge mean noninferiority margins and no increase in move rate. Among qualifiers minimize overall move rate, then maximize surge matching. If none qualify, report none. Carry both gates into new event scenarios irrespective of selection.",
                interpretation="New simulated event seeds, same 712-person held-out pool. Post-hoc exploratory, no replacement of formal results. Report all loads and both gates.")
    if args.audit_only:
        require(load(OUT/"pressure_protocol.json")==plan,"Pressure protocol changed")
    else:
        save(OUT/"pressure_protocol.json",plan)
    development = load(OUT/"pressure_development.json") if args.audit_only else run_stage(dev,design,"pressure_development",GATES,[40],DEV_SEEDS,"equal",args.workers)
    dev_scenarios,checks,trigger = audit(development,dev,design)
    original = load(OUT/"calibration.json")
    baseline = original["summary"]["current"]
    surge_ids = {sid for sid,s in dev_scenarios.items() if s["level"]=="surge"}
    base_surge = summarize([r for r in original["runs"] if r["scenario"] in surge_ids])["current"]
    surge,_ = subset(development,dev_scenarios,"surge")
    qualified = [n for n in GATES if qualifies(development["summary"][n],baseline,min_reduction=.2)
                 and qualifies(surge["summary"][n],base_surge,min_reduction=0)]
    chosen = min(qualified,key=lambda n:(development["summary"][n]["moves_per_100_patient_days"],-surge["summary"][n]["matching_rate"],n)) if qualified else None
    selection = dict(qualified=qualified,chosen=chosen,validation=checks,pressure_counts=trigger)
    if args.audit_only:
        require(load(OUT/"pressure_selection.json")==selection,"Pressure selection changed")
    else:
        save(OUT/"pressure_selection.json",selection)
    print("Exploratory development verified and selected",selection,flush=True)
    evaluated = load(OUT/"pressure_exploratory.json") if args.audit_only else run_stage(test,design,"pressure_exploratory",METHODS,[40,80],SEEDS,"equal",args.workers)
    scenarios,checks,trigger = audit(evaluated,test,design)
    stats = {n:paired_stats(evaluated,scenarios,n) for n in GATES}
    by_level = {}
    for level in LOADS:
        r,s = subset(evaluated,scenarios,level)
        # Low-load baseline may have zero moves in a seed, so ratios are
        # intentionally omitted in such cases by paired_stats.
        by_level[level] = dict(summary=r["summary"],comparison={n:paired_stats(r,s,n) for n in GATES})
    save(OUT/"pressure_summary.json",dict(status="passed",selection=selection,validation=checks,
                                         pressure_counts=trigger,summary=evaluated["summary"],
                                         comparisons=stats,by_level=by_level))
    print("Exploratory test verified",checks,trigger,flush=True)


if __name__=="__main__":
    main()
