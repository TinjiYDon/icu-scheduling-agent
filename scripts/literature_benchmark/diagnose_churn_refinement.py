"""Decompose prior surge transfers and certify isolated fixed-roster alternatives."""
from collections import Counter
from pathlib import Path
from statistics import mean

import run_clinical_los_schedule as los
from churn_roster_solver import solve_fixed_roster
from clinical_los_policy import visible_los
from evaluation import check_assignment
from multistage_policy import visible_features
from run_stability_benchmark import pressure_for
from verify_tie_optimization import states


def main():
    d,_,_=los.freeze();first=los.first
    path=los.OUT/"confirmation.json";audit=first.load(los.OUT/"confirmation_validation.json")
    assert audit["status"]=="passed" and audit["result_sha256"]==first.sha(path)
    result=first.load(path);scenarios=first.restore(result)
    counts={};counterfactual=Counter()
    for level in ("high","surge"):
        counts[level]={}
        for name in result["methods"]:
            totals=Counter();rates=[];waits=[]
            for run in result["runs"]:
                s=scenarios[run["scenario"]]
                if run["method"]!=name or s["level"]!=level:continue
                rates.append(run["metrics"]["moves_per_100_patient_days"]);waits.append(run["metrics"]["weighted_wait_h_per_applicant"])
                move_counts=Counter();pressure=pressure_for(s,d)
                for t,rows,prev,admitted,_,occupied,regret,step in states(s,run):
                    a=step["assignment"];f=check_assignment(rows,s["zones"],prev,s["move_budget"],a)
                    assert f==step["f"]
                    queue=len(rows)>len(s["zones"]);totals["decisions"]+=1;totals["queued_decisions"]+=int(queue)
                    totals["moves"]+=f[5];totals["queued_moves" if queue else "open_moves"]+=f[5]
                    totals["occupancy"]+=len(a);totals["new_admissions"]+=len(set(a)-set(prev))
                    if queue and f[5]:totals["queue_move_states"]+=1
                    by_id={r["pid"]:r for r in rows}
                    for p,b in prev.items():
                        if a[p]!=b:
                            before=s["zones"][b]==by_id[p]["zone"];after=s["zones"][a[p]]==by_id[p]["zone"]
                            totals[f"move_match_{int(before)}_to_{int(after)}"]+=1
                            totals["repeat_moves"]+=int(move_counts[p]>0)
                    if name=="matched_anchor" and level=="surge" and queue and f[5]:
                        visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
                        counterfactual["states"]+=1;counterfactual["original_moves"]+=f[5]
                        for extra in (0,1):
                            alt=solve_fixed_roster(rows,s["zones"],prev,a,s["move_budget"],f[4]+extra,pressure,
                                                   s["los_knots"],admitted,t,move_counts)
                            saving=f[5]-alt["R"]
                            counterfactual[f"saving_states_delta_{extra}"]+=int(saving>0)
                            counterfactual[f"moves_saved_delta_{extra}"]+=saving
                    move_counts.update(p for p,b in prev.items() if a[p]!=b)
            counts[level][name]=dict(**totals,scenes=len(rates),moves_rate=mean(rates),weighted_wait=mean(waits))
    out=los.OUT.parent/"icu_churn_refinement"/"diagnosis.json"
    first.save(out,dict(source_sha256=first.sha(path),levels=counts,isolated_fixed_roster=dict(counterfactual),
                        caution="Prior eighth confirmation now development. Counterfactuals hold prior clinical single-step states/rosters fixed, ignore cumulative credit and future trajectory changes. No ninth data used."))
    print(out,dict(counterfactual),flush=True)


if __name__=="__main__":main()
