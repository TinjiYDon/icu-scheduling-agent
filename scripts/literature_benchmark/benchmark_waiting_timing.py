"""Paired same-state timing, including rolling feature computation."""
from statistics import median
from time import perf_counter

import numpy as np

from evaluation import check_assignment, score_at
from run_waiting_extension import OUT, BASE, freeze, restore, policy_for, fill, load, save, RULES
from verify_tie_optimization import states
from verify_experiment import require


def benchmark():
    design,forecast,_=freeze()
    result=load(OUT/"confirmation.json"); s=restore(result)
    selected=load(OUT/"selection.json")["chosen"]
    seeds=set(sorted({v["seed"] for v in s.values()})[:4]); rows=[]
    for r in result["runs"]:
        scenario=s[r["scenario"]]
        if r["method"]!=BASE or scenario["seed"] not in seeds or scenario["level"] not in ("high","surge"):
            continue
        arrivals=[]; low=0
        for t,base_rows,prev,admitted,history,occupied,regret,step in states(scenario,r):
            if t in (8,25,45,59):
                repeats=[]
                for rep in range(3):
                    timings={}
                    for n in ((BASE,selected) if rep%2==0 else (selected,BASE)):
                        policy=policy_for(n,scenario,design);policy.total_occupied=occupied;policy.total_regret=regret
                        if n in RULES:policy.total_low_admitted=low;policy.total_score_loss=0
                        rs=[dict(row) for row in base_rows];observed=list(arrivals)
                        start=perf_counter();fill(rs,scenario,design,forecast,n,prev,admitted,t,observed)
                        assignment=policy(rs,scenario["zones"],prev,scenario["move_budget"]);elapsed=perf_counter()-start
                        f=check_assignment(rs,scenario["zones"],prev,scenario["move_budget"],assignment)
                        if n==BASE:require(assignment==step["assignment"],"Base replay differs")
                        else:require(f[4]<=step["f"][4] and f[5]<=step["f"][5],"Candidate same-state guard differs")
                        timings[n]=elapsed
                    repeats.append(timings)
                rows.append(dict(scenario=r["scenario"],t=t,repeats=repeats))
            arrivals.append(sum(row["arrival"]==t and row["pid"] not in prev for row in base_rows))
            low+=sum(scenario["patients"][p]["scores"][0]<4 and score_at(scenario["patients"][p],t)<4 for p in step["new"])
    arrays={n:np.array([median(x[n] for x in rec["repeats"]) for rec in rows]) for n in (BASE,selected)}
    stats={n:dict(median_ms=float(np.median(a)*1000),p95_ms=float(np.quantile(a,.95)*1000),
                  paired_median_ratio=float(np.median(a/arrays[BASE]))) for n,a in arrays.items()}
    save(OUT/"same_state_timing.json",dict(states=len(rows),repetitions=3,chosen=selected,summary=stats,records=rows))
    print(stats,flush=True)


if __name__=="__main__":
    benchmark()
