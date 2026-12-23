"""Paired development on historical scenarios. Pass only current shadow action."""
import json
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from statistics import mean
from time import perf_counter

from analyze_equity_groups import group_metrics
from analyze_first_placement import first_placement_metrics
from clinical_los_policy import visible_los
from coupled_recourse import Coupled, Rule
from recoverable_recourse import Recoverable
from ward_recourse import WardRecourse
from run_stability_benchmark import pressure_for
from coupled_recourse import features,GROUPS
from pathlib import Path
from evaluation import simulate
from multistage_policy import visible_features
from recourse_archive import OUT, BASE, ARCHIVE, archived, decomposition, load, sha

RULES = {"strict":Rule(0,0,0), "guard":Rule(40,0), "ledger":Rule(40,40)}
RECOVER = {"hold":Rule(50,50,2), "look":Rule(50,50,2,6,12),
           "protect":Rule(50,0,2,6,12)}
RULES.update(RECOVER)
WARD = {"paths":Rule(horizon=6,samples=8,price=0), "reserve":Rule(horizon=6,samples=8,price=.25)}
RULES.update(WARD)
DESIGN = load(ARCHIVE/"protocol.json")["design"]
FORECAST = None


def summarize(s, run):
    tr = run["trace"]
    v = run["metrics"]
    return dict(moves=v["moves"],rate=v["moves_per_100_patient_days"],match=v["matching_rate"],
        weighted=v["weighted_wait_h_per_applicant"],
        **group_metrics(s,tr),**first_placement_metrics(s,tr),**decomposition(s,tr))


def replay(name, s, ref):
    global FORECAST
    if RULES[name].samples and FORECAST is None:
        from multistage_forecast_v2 import load_training_forecast_v2
        FORECAST=load_training_forecast_v2()
    a = {p:0 for p in s["initial"]}
    history = []
    cls = Recoverable if name in RECOVER else Coupled
    if name in WARD or name in RECOVER:
        cls = WardRecourse if name in WARD else Recoverable
        model = cls(RULES[name],s["initial"],s["los_knots"],FORECAST,s["seed"],DESIGN,pressure_for(s,DESIGN))
    else:
        model = cls(RULES[name],s["initial"],s["los_knots"],FORECAST,s["seed"])
    balances=Counter()
    def act(rows,zones,prev,M):
        tick = len(history)
        visible_features(rows,s["patients"],DESIGN,a,prev,tick)
        visible_los(rows,s["patients"])
        history.append(sum(r["arrival"]==tick and r["pid"] not in prev for r in rows))
        plan = model.decide(rows,zones,prev,M,ref[tick],a,tick,history)
        by={r["pid"]:r for r in rows}
        prev_ref=ref[tick-1] if tick else s["initial"]
        before={p:prev_ref[p] for p in prev}
        old,new=features(ref[tick],before,by,zones),features(plan,prev,by,zones)
        for g in GROUPS:
            balances[g]+=new[g,"move"]-old[g,"move"]
        model.audit[-1]["move_over"]=max(0,max(balances.values()))
        a.update({p:tick for p in plan if p not in prev})
        return plan
    run = simulate(s,act,s["move_budget"],4)
    if run["metrics"]["fallback_count"] or any(step["assignment"].keys()!=ref[t].keys() for t,step in enumerate(run["trace"])):
        raise AssertionError("unpaired simulation")
    counters = model.audit
    results = summarize(s,run)
    results.update(changed=sum(x["divergence"]>0 for x in counters),
                   slack=sum(x["slack"]>0 for x in counters),
                   excess=sum(x["regret"]>x["limit"] for x in counters),
                   first_loss=sum(x["first_loss"]>0 for x in counters),
                   match_over=sum(x["match_over"]>0 for x in counters),
                   move_over=sum(x.get("move_over",0)>0 for x in counters))
    return dict(metrics=results,trace=[dict(assignment=x["assignment"],**z) for x,z in zip(run["trace"],counters)])


def task(args):
    sid,s,ref,control,names = args
    results = {n:replay(n,s,ref) for n in names}
    return dict(id=sid,level=s["level"],layout=s["layout"],seed=s["seed"],beds=len(s["zones"]),
                baseline=control,runs=results)


def batches(stage, names, levels, seeds):
    for sid,s,r in archived(stage):
        if s["level"] not in levels or (seeds and s["seed"]%100>seeds):
            continue
        yield sid,s,[x["assignment"] for x in r[BASE]["trace"]],summarize(s,r[BASE]),names


def main():
    p = ArgumentParser()
    p.add_argument("label")
    p.add_argument("--methods",nargs="+",default=list(RULES),choices=list(RULES))
    p.add_argument("--stages",nargs="+",default=["confirmation"],choices=["confirmation","capacity_sensitivity"])
    p.add_argument("--seeds",type=int,default=0)
    p.add_argument("--workers",type=int,default=8)
    p.add_argument("--levels",nargs="+",default=["surge"])
    args = p.parse_args()
    OUT.mkdir(exist_ok=True)
    path = OUT/(args.label+".jsonl")
    start = perf_counter()
    with path.open("x",encoding="utf-8") as file, ProcessPoolExecutor(max_workers=args.workers) as pool:
        manifest = dict(args=vars(args),rules={n:asdict(RULES[n]) for n in args.methods},
                        sources={n:sha(Path(__file__).with_name(n+".py")) for n in ("coupled_recourse","recoverable_recourse","ward_recourse","run_coupled_recourse","recourse_archive")})
        file.write(json.dumps(manifest)+"\n")
        for stage in args.stages:
            data = []
            for x in pool.map(task,batches(stage,args.methods,args.levels,args.seeds)):
                data.append(x)
                file.write(json.dumps(x,separators=(",",":"),allow_nan=False)+"\n")
                file.flush()
                if len(data)%16==0:
                    print(stage,len(data),round(perf_counter()-start,1),"s",flush=True)
            for name in [BASE]+args.methods:
                rows = [r["baseline"] if name==BASE else r["runs"][name]["metrics"] for r in data]
                print(stage,name,{k:round(mean(r.get(k,0) for r in rows),5) for k in ("rate","current_high_move_rate","unprotected_move_rate","current_high_matching_rate","unprotected_matching_rate","match","high_new_first_match_rate","ordinary_mean_wait_h")},
                      {k:sum(r.get(k,0) for r in rows) for k in ("moves","lateral","return","new_wrong","end","changed","slack","excess","first_loss","match_over","move_over")},flush=True)


if __name__=="__main__":
    main()

