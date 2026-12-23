"""Fifth-cohort-only amendment to a deterministic literature forecast.

The earlier sampled-Vanc development results remain archived. The refined
deterministic Vanc adapter uses conditional point forecasts to avoid fresh
Monte Carlo duration noise at every epoch. The HIFO-inspired sample-based
adapter and the frozen primary experiment are unaffected.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from evaluation import check_assignment, evaluate_trace, score_at, simulate
from multistage_literature import solve_anticipatory
from multistage_point_forecast import point_path
from multistage_policy import visible_features
import run_multistage as core
from run_stability_benchmark import HIGH
from run_waiting_optimization import analyze_pair, summary, restore
from stability_model import priority_cutoff
from verify_experiment import direct_totals, close, require
from verify_tie_optimization import states


OUT=core.OUT/"literature_point"
POINT={"vanc_point12":12,"vanc_point36":36}


def freeze():
    d,_,_=core.freeze()
    OUT.mkdir(exist_ok=True)
    path=OUT/"protocol.json"
    plan=dict(primary_protocol_sha256=core.sha(core.OUT/"experiment_protocol.json"),
              primary_selection_sha256=core.sha(core.OUT/"selection.json"),
              prior_literature_protocol_sha256=core.sha(core.OUT/"literature_protocol.json"),
              prior_literature_development_sha256=core.sha(core.OUT/"literature_development.json"),
              source_sha256={n:core.sha(Path(__file__).with_name(n)) for n in ("run_multistage_literature_point.py","multistage_point_forecast.py","multistage_literature.py")},
              reason="Vanc deterministic ILP originally used a freshly resampled single realized model LOS path each decision. On the fifth development pool this created extreme transfers (114.3/96.2 per100 occupied days at costs 12/36). To represent deterministic anticipated discharge more faithfully, replace only the Vanc path with conditional point mean LOS and arrival counts/persistence, all via visible information and historic training. Old development outputs retained. This correction was made before any sixth-cohort literature run. HIFO stochastic sample planning unchanged.",
              candidates=POINT,selection="Same predeclared literature point safety margins and ranking as original protocol; select Vanc among two point forecast costs, HIFO among two original stochastic costs. Same eight development scenes. Main tested policy and main protocol already frozen; no sixth-cohort literature outcomes used.",
              comparison="32 prelisted high/surge scenes from sixth-cohort primary test. Same ICU domain and data. Vanc deterministic forward patient-ward plan, HIFO-inspired root-shared two-stage stochastic ward flow. All root decisions strict W and maximal occupancy; no novel cumulative budget imposed. 0.20-second CP solver cap, status and fallback logged.")
    if path.exists():require(core.load(path)==plan,"Point literature amendment changed")
    else:core.save(path,plan)
    return d


def point_trajectory(name,s,d):
    model=core.MODEL;admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter()
        visible_features(rows,s["patients"],d,admitted,prev,t)
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        seed=(s["seed"]*1000003+t*9176+479)%2**32
        path=point_path(rows,prev,admitted,t,arrivals,2,seed,model,beds=len(zones))
        assignment,stats=solve_anticipatory(rows,zones,prev,M,[path],tick=t,admitted=admitted,
                                            move_cost=POINT[name],mode="vanc",time_limit=.20)
        f=check_assignment(rows,zones,prev,M,assignment)
        require(f[1]==priority_cutoff(rows,zones,prev)[3],"Point Vanc lost strict priority")
        changes=[p for p,b in prev.items() if assignment[p]!=b];moved.update(changes)
        high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(assignment)-set(prev)})
        audits.append(dict(guard=None,solver_stats=stats,priority_loss=0,solver_seconds=perf_counter()-start))
        return assignment

    result=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and result["metrics"]["fallback_count"]==0,"Point Vanc trajectory failed")
    for step,record in zip(result["trace"],audits):step.update(record)
    result["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,priority_loss_steps=0)
    r=core.enrich(s,dict(method=name,**result));r["metrics"].update(severe_violations=None,reference_improvements=None)
    return r


def methods_for(stage):
    return tuple(POINT) if stage=="development" else tuple(core.load(OUT/"selection.json")["chosen"].values())


def one_job(payload):
    record,names,d=payload
    s=record["scenario"]
    return record["id"],[dict(scenario=record["id"],**(point_trajectory(n,s,d) if n in POINT else core.run_trajectory(n,s,d))) for n in names]


def records(d,stage):
    if stage=="development":return core.records_for(core.load(core.DEV)["profiles"],d,"literature_development")
    return core.records_for(core.load(core.TEST)["profiles"],d,"literature")


def run_stage(d,stage,workers):
    source=core.sha(OUT/"protocol.json");selected=core.sha(OUT/"selection.json") if stage=="confirmation" else None
    items=records(d,stage);names=methods_for(stage)
    manifest=dict(protocol_sha256=source,selection_sha256=selected,methods=list(names),scenarios={r["id"]:r["sha256"] for r in items})
    path=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if path.exists():require(core.load(path)["manifest"]==manifest,"Existing point stage differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Point checkpoint differs")
            for line in stream:
                if line.strip():rec=json.loads(line);done[rec["id"]]=rec["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=core.init_worker) as executor:
        for f in as_completed([executor.submit(one_job,(r,names,d)) for r in items if r["id"] not in done]):
            sid,runs=f.result();done[sid]=runs
            stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,separators=(",",":"),allow_nan=False)+"\n");stream.flush()
            if len(done)%4==0 or len(done)==len(items):print("point",stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[r for rec in items for r in done[rec["id"]]]
    core.compact_save(path,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,summary=summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def audit(d,stage):
    result=core.load(OUT/f"{stage}.json");s=restore(result)
    manifest=result["manifest"];expected={r["id"]:r["sha256"] for r in records(d,stage)}
    require(manifest["protocol_sha256"]==core.sha(OUT/"protocol.json") and manifest["scenarios"]==expected=={r["id"]:r["sha256"] for r in result["scenarios"]},"Point manifest differs")
    if stage=="confirmation":require(manifest["selection_sha256"]==core.sha(OUT/"selection.json"),"Point selection changed")
    require(tuple(result["methods"])==methods_for(stage),"Point methods changed")
    counts=Counter();statuses={n:Counter() for n in result["methods"]};seen=set()
    for r in result["runs"]:
        n,sid=r["method"],r["scenario"];sc=s[sid];m=r["metrics"]
        require((sid,n) not in seen,"Duplicate point run");seen.add((sid,n))
        actual=evaluate_trace(sc,r["trace"],sc["move_budget"],HIGH)
        direct_totals(sc,r["trace"],m,HIGH)
        for k,v in actual.items():
            if isinstance(v,(int,float)) or v is None:close(v,m[k])
        for t,rows,prev,admitted,_,_,_,step in states(sc,r):
            f=check_assignment(rows,sc["zones"],prev,sc["move_budget"],step["assignment"])
            require(f[1]==priority_cutoff(rows,sc["zones"],prev)[3] and step["priority_loss"]==0,"Point adapter priority violation")
            status=step["solver_stats"]
            require(int(status["optimal"])+int(status["feasible"])+int(status["fallback"])==1,"Solver status disagreement")
            if status["optimal"]:close(status["objective"],status["bound"])
            statuses[n][status["status"]]+=1;counts["decisions"]+=1
        require(m["fallback_count"]==0,"Point trajectory runtime fallback")
        counts["trajectories"]+=1
    require(seen=={(sid,n) for sid in s for n in result["methods"]},"Incomplete point pairing")
    for n,row in summary(result["runs"]).items():
        for k,v in row.items():close(v,result["summary"][n][k])
    validation=dict(status="passed",scenarios=len(s),**counts,solver_status={n:dict(a) for n,a in statuses.items()})
    core.save(OUT/f"{stage}_validation.json",validation);print("Point validation",validation,flush=True)
    return result,s


def select(d):
    r,s=audit(d,"development");original=core.load(core.OUT/"literature_development.json")
    require({x["id"]:x["sha256"] for x in original["scenarios"]}=={x["id"]:x["sha256"] for x in r["scenarios"]},"Literature development pairing changed")
    hifo=[x for x in original["runs"] if x["method"].startswith("hifo")]
    baseline=[dict(scenario=sid,**core.run_trajectory(core.BASE,scenario,d)) for sid,scenario in s.items()]
    table=summary(r["runs"]+hifo+baseline);chosen={};checks={}
    for label,options in (("vanc",tuple(POINT)),("hifo",("hifo1","hifo3"))):
        cv={}
        for n in options:
            x,b=table[n],table[core.BASE]
            safe=x["matching_rate"]-b["matching_rate"]>=core.MARGINS["matching"] and x["admission_rate"]-b["admission_rate"]>=core.MARGINS["admission"] and x["high_mean_wait_h"]-b["high_mean_wait_h"]<=core.MARGINS["high_wait"]
            cost=2*x["weighted_wait_h_per_applicant"]+x["moves_per_100_patient_days"]/10+100*(1-x["matching_rate"])
            cv[n]=dict(safe=safe,ranking_cost=cost)
        chosen[label]=min(options,key=lambda n:(not cv[n]["safe"],cv[n]["ranking_cost"],n));checks[label]=cv
    core.save(OUT/"selection.json",dict(chosen=chosen,point_checks=checks,summary=table));print(chosen,checks,flush=True)


def analyze(d):
    r,s=audit(d,"confirmation");formal=core.load(core.OUT/"confirmation.json");ids={x["id"]:x["sha256"] for x in formal["scenarios"]}
    require(all(ids[x["id"]]==x["sha256"] for x in r["scenarios"]),"Point formal scenario differs")
    runs=r["runs"]+[x for x in formal["runs"] if x["scenario"] in s];chosen=core.load(core.OUT/"selection.json")["chosen"]
    stats=dict(summary=summary(runs),comparisons={n:analyze_pair(runs,s,chosen,n) for n in r["methods"]})
    core.save(OUT/"statistics.json",stats);print("Point literature statistics saved",flush=True)


def main():
    parser=argparse.ArgumentParser();parser.add_argument("stage",choices=("development","select","confirmation","verify"));parser.add_argument("--workers",type=int,default=4);args=parser.parse_args()
    d=freeze()
    if args.stage=="select":select(d)
    elif args.stage=="verify":analyze(d)
    else:run_stage(d,args.stage,args.workers)


if __name__=="__main__":main()
