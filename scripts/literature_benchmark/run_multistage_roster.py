"""Second development stage, extending the sealed forecast-refinement experiment."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

import run_multistage_refinement as first
from evaluation import check_assignment, simulate, score_at
from multistage_policy import visible_features
from multistage_roster_policy import RosterConfig, RosterPolicy
from run_stability_benchmark import HIGH, pressure_for
from stability_model import priority_cutoff
from verify_experiment import require

OUT=first.OUT/"roster_extension"
RULES={"locked_prior":RosterConfig(),"congestion_anchor":RosterConfig(anchor="congestion",horizon=0,variants=0),
       "locked_congestion":RosterConfig(anchor="congestion")}
MODEL=None


def freeze():
    d,model,_=first.freeze()
    OUT.mkdir(parents=True,exist_ok=True)
    prior=first.load(first.OUT/"development_validation.json")
    require(prior["status"]=="passed" and prior["result_sha256"]==first.sha(first.OUT/"development.json")
            and prior["selection_recomputed"]==first.load(first.OUT/"selection.json"),"First development not verified")
    files=("multistage_roster_policy.py","multistage_admission_refinement.py","run_multistage_roster.py")
    sources={n:first.sha(Path(__file__).with_name(n)) for n in files}
    plan=dict(first_protocol=first.sha(first.OUT/"protocol.json"),first_development=prior["result_sha256"],
              first_selection=first.sha(first.OUT/"selection.json"),source_sha256=sources,
              sealed_cohort=first.sha(first.TEST),rules={n:asdict(c) for n,c in RULES.items()},
              stages=first.load(first.OUT/"protocol.json")["stages"],
              rationale="Second exploratory development because no first-stage candidate improved both metrics. Preserve exact waiting anchor admission roster in every root action; compare prior anchor, revised deterministic congestion anchor alone, and revised anchor plus allocation rollout. Fixed roster only at current decision; consequences propagate through future states. Future recourse is prior bounded waiting policy. No seventh cohort outcomes in either selection.",
              selection="Same point margins and ranking policy as first stage over original 4 plus 3 roster arms. All choices are frozen before accessing seventh. Confirmation includes the original three controls, forecast-only, first-stage best strict and flex, selected and best safe roster arm if distinct. Practical and statistical criteria unchanged.")
    path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)),"Roster protocol changed")
    else:first.save(path,plan)
    return d,model,plan


def init_worker():
    global MODEL
    first.init_worker();MODEL=first.MODEL


def run_trajectory(name,s,d,model=None):
    if name not in RULES:return first.run_trajectory(name,s,d,model)
    model=model or MODEL
    prior=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy=RosterPolicy(RULES[name],pressure_for(s,d),d,model,prior,s["seed"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t)
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        a=policy.decide(rows,zones,prev,M,admitted,t,arrivals)
        f=check_assignment(rows,zones,prev,M,a);g=dict(policy.last_audit);stats=dict(policy.last_stats)
        loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*g["raw_loss_score"] and sorted(set(a)-set(prev))==g["anchor_admissions"],"Roster admission audit differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        audits.append(dict(guard=g,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Roster solver failure")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                        priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=name,**r))
    for key in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][key+"_steps"]=sum(a["solver_stats"][key] for a in audits)
    return r


def one_job(payload):
    rec,names,d=payload
    return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def methods_for(stage):
    if stage=="development":return tuple(RULES)
    c=first.load(OUT/"selection.json");prior=first.load(first.OUT/"selection.json")
    return tuple(dict.fromkeys(n for n in (first.BASE,first.OLD,first.PRIOR_WAIT,"forecast_v2_only",
                                         prior["chosen"],prior["best_strict"],c["chosen"],c["best_roster"]) if n))


def run_stage(d,stage,workers,plan):
    if stage!="development":
        v=first.load(OUT/"development_validation.json")
        require(v["status"]=="passed" and v["result_sha256"]==first.sha(OUT/"development.json")
                and v["protocol_sha256"]==first.sha(OUT/"protocol.json")
                and v["selection_recomputed"]==first.load(OUT/"selection.json"),"Roster selection not verified")
    names=methods_for(stage)
    items=first.records_for(first.load(first.DEV if stage=="development" else first.TEST)["profiles"],d,stage)
    manifest=dict(protocol_sha256=first.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if stage=="development" else first.sha(OUT/"selection.json"),
                  methods=list(names),scenarios={r["id"]:r["sha256"] for r in items})
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing roster stage differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Roster checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as executor:
        for f in as_completed([executor.submit(one_job,(rec,names,d)) for rec in items if rec["id"] not in done]):
            sid,runs=f.result();done[sid]=runs;stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[r for rec in items for r in done[rec["id"]]]
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,summary=first.summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def select(result,scenarios):
    prior=first.load(first.OUT/"development.json");require(prior["manifest"]["scenarios"]==result["manifest"]["scenarios"],"Different development scenarios")
    runs=prior["runs"]+result["runs"]
    heavy,hs=first.subset(runs,scenarios,lambda s:s["level"] in ("high","surge"));whole=first.summary(runs);hm=first.summary(heavy)
    seeds=sorted({s["seed"] for s in hs.values()})
    parts=[first.summary(first.subset(heavy,hs,lambda s:s["seed"] in p)[0]) for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    def gains(a,b):return 1-a["weighted_wait_h_per_applicant"]/b["weighted_wait_h_per_applicant"],1-a["moves_per_100_patient_days"]/b["moves_per_100_patient_days"]
    candidates={}
    for n,cfg in {**first.RULES,**RULES}.items():
        checks={label:{**first.point_safeguards(t[n],t[first.BASE]),"low_tail":t[n]["low_p90_wait_h"]-t[first.BASE]["low_p90_wait_h"]<=1} for label,t in (("overall",whole),("heavy",hm))}
        safe=all(all(x.values()) for x in checks.values()) and (cfg.flexible or whole[n]["priority_loss_steps"]==0)
        w,m=gains(hm[n],hm[first.BASE]);halves=[gains(x[n],x[first.BASE]) for x in parts]
        candidates[n]=dict(safe=safe,checks=checks,wait_reduction=w,move_reduction=m,half_gains=halves,
                           qualified=safe and w>=first.WAIT_TARGET and m>=first.MOVE_TARGET and all(i>=0 and j>=0 for i,j in halves),
                           joint_direction=safe and w>0 and m>0,directional=safe and (w>0 or m>0),
                           minimum=min(w/first.WAIT_TARGET,m/first.MOVE_TARGET),total=w/first.WAIT_TARGET+m/first.MOVE_TARGET)
    def best(names):
        for status in ("qualified","joint_direction","directional","safe"):
            good=[n for n in names if candidates[n][status]]
            if good:return max(good,key=lambda n:((candidates[n]["minimum"],candidates[n]["total"]) if status=="qualified" else (candidates[n]["total"],candidates[n]["minimum"]),n))
        return None
    chosen=best(list(candidates)) or max(candidates,key=lambda n:candidates[n]["total"])
    return dict(chosen=chosen,best_roster=best(list(RULES)),qualified=candidates[chosen]["qualified"],candidates=candidates,overall=whole,heavy=hm)


def main():
    p=argparse.ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);args=p.parse_args()
    d,_,plan=freeze()
    if args.stage=="select":
        from verify_multistage_roster import audit_stage
        r,s=audit_stage("development",d,plan);c=select(r,s);first.save(OUT/"selection.json",c)
        print("Selected",c["chosen"],"best roster",c["best_roster"],"joint",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,v,flush=True)
    elif args.stage=="verify":
        from verify_multistage_roster import audit_stage
        c=first.load(OUT/"selection.json")["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s=audit_stage(stage,d,plan);stat=first.analyze(r,s,c);first.save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,args.stage,args.workers,plan)


if __name__=="__main__":main()
