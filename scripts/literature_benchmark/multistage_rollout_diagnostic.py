"""Offline counterfactual diagnosis of forecast error vs limited candidate search.

Only the sixth, now-development, cohort is read. Actual future event paths
are used exclusively for oracle diagnostics, never as policy inputs.
"""
from statistics import mean
from pathlib import Path

from multistage_frontier import generate_candidates
from multistage_forecast import load_training_forecast, sample_paths
from multistage_policy import visible_features, rollout_value, mean_value, rank_value, safeguarded
from run_multistage import OUT as PREVIOUS, BASE, RULES, restore, load, save, pressure_for
from verify_tie_optimization import states


OUT=PREVIOUS.parent/"icu_multistage_refinement"
TIMES=(6,12,24,36,48,55)


def choose(candidates, values, cfg):
    ref=values[0]
    candidates_idx=[i for i,v in enumerate(values) if safeguarded(v,ref)]
    return min(candidates_idx,key=lambda i:(rank_value(values[i],cfg),i))


def run():
    result=load(PREVIOUS/"confirmation.json"); scenarios=restore(result)
    config=RULES[load(PREVIOUS/"selection.json")["chosen"]]
    design=load(PREVIOUS/"experiment_protocol.json")["design"]
    forecast=load_training_forecast(); seeds=set(sorted({s["seed"] for s in scenarios.values()})[:6]); records=[]
    for run in result["runs"]:
        s=scenarios[run["scenario"]]
        if run["method"]!=BASE or s["level"] not in ("high","surge") or s["seed"] not in seeds:continue
        arrivals=[];pressure=pressure_for(s,design);M=s["move_budget"]
        for t,rows,prev,admitted,history,occupied,regret,step in states(s,run):
            visible_features(rows,s["patients"],design,admitted,prev,t)
            arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
            if t not in TIMES:continue
            seed=(s["seed"]*1000003+t*9176+479)%2**32
            original,guard=generate_candidates(rows,s["zones"],prev,M,pressure,occupied,regret,seed=seed,variants=config.variants)
            broad,unused=generate_candidates(rows,s["zones"],prev,M,pressure,occupied,regret,seed=seed,variants=8)
            candidates=original.copy();seen={tuple(sorted(c["assignment"].items())) for c in candidates}
            for c in broad:
                key=tuple(sorted(c["assignment"].items()))
                if key not in seen:candidates.append(c);seen.add(key)
            paths=sample_paths(rows,prev,admitted,t,arrivals,config.horizon,config.samples,seed,forecast,beds=len(s["zones"]))
            def value(c,path):return rollout_value(c,guard,rows,s["zones"],prev,admitted,t,M,pressure,design,path,config.horizon,regret)
            forecast_values=[mean_value([value(c,path) for path in paths]) for c in original]
            actual_values=[mean_value([value(c,s)]) for c in candidates]
            selected=choose(original,forecast_values,config)
            oracle_narrow=choose(original,actual_values[:len(original)],config)
            oracle_broad=choose(candidates,actual_values,config)
            record=dict(scenario=run["scenario"],t=t,level=s["level"],narrow=len(original),expanded=len(candidates),
                selected=selected,oracle_narrow=oracle_narrow,oracle_expanded=oracle_broad,
                predicted=forecast_values[selected],predicted_baseline=forecast_values[0],actual_baseline=actual_values[0],
                actual_selected=actual_values[selected],actual_oracle_narrow=actual_values[oracle_narrow],
                actual_oracle_expanded=actual_values[oracle_broad])
            records.append(record)
    fields=("weighted_wait","queue_value","moves","mismatch_rate","initial_high_wait","current_high_wait")
    def aggregate(rs):
        base="actual_baseline"
        return dict(n=len(rs),mean_candidates=mean(x["narrow"] for x in rs),mean_expanded=mean(x["expanded"] for x in rs),
            chosen_changes=sum(x["selected"]!=0 for x in rs),oracle_changes=sum(x["oracle_narrow"]!=0 for x in rs),
            expanded_changes=sum(x["oracle_expanded"]!=0 for x in rs),
            forecast_chosen_actually_guarded=sum(x["selected"]!=0 and safeguarded(x["actual_selected"],x[base]) for x in rs),
            gains={label:{k:mean(x[base][k]-x[label][k] for x in rs) for k in fields} for label in (
                "actual_selected","actual_oracle_narrow","actual_oracle_expanded")},
            forecast_move_gain=mean(x["predicted_baseline"]["moves"]-x["predicted"]["moves"] for x in rs))
    summary=dict(all=aggregate(records),opportunities=aggregate([x for x in records if x["narrow"]>1]),
                 description="True future counterfactual under identical root and fixed baseline continuation, only diagnostic on prior sixth data. Oracle is optimistic relative to given candidates, not a full dynamic optimum.")
    OUT.mkdir(exist_ok=True)
    save(OUT/"rollout_diagnosis.json",dict(summary=summary,records=records))
    print(summary,flush=True)


if __name__=="__main__":run()
