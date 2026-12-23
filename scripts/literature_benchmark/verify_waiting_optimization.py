"""Independent trajectory and same-state safeguard checks for the waiting model."""
from collections import Counter
from statistics import mean
from time import perf_counter

from evaluation import check_assignment, evaluate_trace, score_at
from pressure_exact import PressureGuardedPolicy
from run_stability_benchmark import CONFIGS, HIGH, pressure_for
from stability_model import priority_cutoff
from verify_experiment import direct_totals, require, close
from verify_tie_optimization import states


def audit_stage(result, design, forecast, stage):
    from run_waiting_optimization import (OUT, DEV, TEST, BASE, TIE, CANDIDATES, LITERATURE,
        AGE_GUARD, LOSS_BUDGET_BP, add_metrics, methods_for, restore, scenario_records,
        fill_features, policy_for, sources, sha, summary, load)
    manifest=result["manifest"]
    require(manifest["source_sha256"]==sources() and manifest["protocol_sha256"]==sha(OUT/"protocol.json"),"Code or protocol changed")
    if stage!="development":
        require(manifest["selection_sha256"]==sha(OUT/"selection.json"),"Selection changed after confirmation")
    scenarios=restore(result)
    regenerated=scenario_records(load(DEV if stage=="development" else TEST)["profiles"],design,stage)
    require(manifest["scenarios"]=={x["id"]:x["sha256"] for x in regenerated},"Scenario regeneration mismatch")
    require(tuple(result["methods"])==methods_for(stage),"Methods not frozen")
    for s in scenarios.values():
        require(len({p["profile_id"] for p in s["patients"].values()})==len(s["patients"]),"Repeated subject in scenario")
    seen=set();counts=Counter(); paths=Counter(); runtime=Counter(); start=perf_counter()
    for run in result["runs"]:
        name,sid=run["method"],run["scenario"];s=scenarios[sid]; m=run["metrics"]
        require((sid,name) not in seen,"Duplicate paired trajectory");seen.add((sid,name))
        totals=evaluate_trace(s,run["trace"],s["move_budget"],HIGH)
        for k,v in totals.items():
            if isinstance(v,(float,int)) or v is None:
                close(v,m[k])
        direct_totals(s,run["trace"],m,HIGH)
        independent=add_metrics(s,dict(trace=run["trace"],metrics={}))["metrics"]
        for k,v in independent.items():
            close(v,m[k])
        require(m["fallback_count"]==0,"Solver fallback")
        counts["trajectories"]+=1
        counts["decisions"]+=len(run["trace"])
        if name in LITERATURE:
            continue
        pressure=pressure_for(s,design); arrivals=[];total_low=total_loss=0
        for t,rows,prev,admitted,history,occupied,regret,step in states(s,run):
            fill_features(rows,s,design,forecast,name,prev,admitted,t,arrivals)
            assignment=step["assignment"];a=step["guard"]
            f=check_assignment(rows,s["zones"],prev,s["move_budget"],assignment)
            require(step["f"]==f,"Physical allocation objective differs")
            raw=priority_cutoff(rows,s["zones"],prev)[3]
            require(raw-f[1]==step["priority_loss"],"Raw score loss mismatch")
            baseline=PressureGuardedPolicy(CONFIGS["budget_010"],pressure,"pressure_queue")
            baseline.total_occupied,baseline.total_regret=occupied,regret
            ref=baseline(rows,s["zones"],prev,s["move_budget"])
            rf=check_assignment(rows,s["zones"],prev,s["move_budget"],ref)
            counts["same_state_references"]+=1
            if name not in CANDIDATES:
                require(f[1]==raw and a==baseline.last_audit,"Strict baseline or tie guard differs")
                continue
            for k in ("priority_optimum","locked_mismatch","minimum_mismatch","mismatch_upper","allowance","pressure_protected","cumulative_limit","cumulative_occupied"):
                require(a[k]==baseline.last_audit[k],"Reference guard mismatch "+k)
            require(a["ref_moves"]==rf[5] and a["ref_mismatch"]==rf[4] and f[5]<=rf[5] and f[4]<=rf[4],"Same-state matching/movement worsened")
            lookup={r["pid"]:r for r in rows}
            pending=set(lookup)-set(prev)
            severe={p for p in pending if max(lookup[p]["score"],lookup[p]["initial_score"])>=HIGH}
            new=set(assignment)-set(prev);ref_new=set(ref)-set(prev)
            require(new&severe==ref_new&severe==set(a["severe_ref"])==set(a["severe_selected"]) and a["severe_equal"],"Severe admission membership differs")
            low=pending-severe; count=len(ref_new&low);total_low+=count
            clear=all(lookup[p]["score"]<HIGH for p in pending-ref_new)
            cap=min(CANDIDATES[name][-1],count,(total_low*LOSS_BUDGET_BP//10000)-total_loss) if clear else 0
            loss=(raw-f[1])//100
            require(raw-f[1]==loss*100 and 0<=loss<=cap and a["raw_loss_score"]==loss and a["loss_cap"]==cap,"Score loss budget exceeded")
            total_loss+=loss
            require(a["total_score_loss"]==total_loss and a["total_low_admitted"]==total_low and a["cumulative_loss_limit"]==total_low*LOSS_BUDGET_BP//10000,"Cumulative score loss differs")
            require(len(new&low)==count and a["n_low_ref"]==count,"Ordinary admission count differs")
            if count:
                cutoff=min(lookup[p]["score"] for p in low&ref_new)
                require(a["low_cutoff"]==cutoff and all(lookup[p]["score"]>=cutoff-1 for p in low&new),"Low score cutoff exceeded")
            minimum_score=min((lookup[p]["score"] for p in new),default=13)
            require(not any(lookup[p]["wait_steps"]>=AGE_GUARD and lookup[p]["score"]>minimum_score for p in low-new),"Aged applicant bypassed by lower score")
            before=sum(lookup[p]["waiting_cost"] for p in ref_new);after=sum(lookup[p]["waiting_cost"] for p in new)
            require(after<=before and before==a["ref_waiting_cost"] and after==a["waiting_cost"],"Forecast waiting cost accounting differs")
            require((before==after)==(assignment==ref),"Equal forecast cost altered concrete default assignment")
            H=sum(lookup[p]["remaining_est_steps"]*(100+pressure[s["zones"][b]]) for p,b in assignment.items() if lookup[p]["zone"]!=s["zones"][b])
            require(a["forecast_cost"]==H,"Forecast exposure differs")
            actual_regret=max(0,f[4]-baseline.last_audit["minimum_mismatch"])
            require(a["regret"]==actual_regret and a["cumulative_regret"]==regret+actual_regret<=a["cumulative_limit"],"Matching credit differs")
            paths[step["solver_stats"]["path"]]+=1
            counts["candidate_protected_decisions"]+=1
            counts["strict_cost_improvements"]+=int(after<before)
            counts["lower_score_decisions"]+=int(loss>0)
            # Deterministic replay of a prespecified subset of the actual choices, including non-improving decisions.
            if t in (8,25,45,59) and s["seed"] in sorted({x["seed"] for x in scenarios.values()})[:2]:
                policy=policy_for(name,s,design);policy.total_occupied=occupied;policy.total_regret=regret
                policy.total_low_admitted=total_low-count;policy.total_score_loss=total_loss-loss
                begin=perf_counter(); replay=policy(rows,s["zones"],prev,s["move_budget"]);runtime[name]+=perf_counter()-begin
                require(replay==assignment and policy.last_audit==a,"Sampled deterministic waiting replay differs")
                counts["candidate_replays"]+=1
        if name in CANDIDATES:
            require(total_loss==m["priority_loss_score"] and total_low==m["low_admissions"],"Trajectory score loss/low admission metrics differ")
    require(seen=={(sid,name) for sid in scenarios for name in result["methods"]},"Incomplete pair grid")
    for name,metrics in summary(result["runs"]).items():
        for k,v in metrics.items():
            close(v,result["summary"][name][k])
    return scenarios,dict(status="passed",scenarios=len(scenarios),**counts,solver_paths=dict(paths),audit_seconds=perf_counter()-start)
