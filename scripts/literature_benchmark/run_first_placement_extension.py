"""Two further admission-neighborhood candidates; same development cases."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor,as_completed
from dataclasses import asdict
import json
from pathlib import Path
from time import perf_counter

import run_first_placement as base
from analyze_equity_groups import group_metrics,group_summary
from analyze_first_placement import first_placement_metrics,placement_summary
from first_placement_extension_policy import RULES as NEW,ExtensionPolicy
from placement_forecast import forecast_errors
from clinical_los_policy import visible_los
from evaluation import check_assignment,score_at,simulate
from multistage_policy import visible_features
from run_stability_benchmark import HIGH,pressure_for
from stability_model import priority_cutoff
from verify_experiment import require

first=base.first;prior=base.prior
OUT=base.OUT/"extension";DEV,TEST=base.DEV,base.TEST
BASE,PRIOR,CLINICAL,RISK,EQUITY,LATEST=base.CONTROLS
CONTROLS=base.CONTROLS;RULES={**base.RULES,**NEW};SPECS=base.SPECS
MOVE_TARGET,FIRST_TARGET,WAIT_LIMIT,MATCH_MARGIN,MOVE_MARGIN,WAIT_RETAIN=(base.MOVE_TARGET,base.FIRST_TARGET,base.WAIT_LIMIT,base.MATCH_MARGIN,base.MOVE_MARGIN,base.WAIT_RETAIN)
records_for=base.records_for;scopes=base.scopes;analyze=base.analyze
MODEL=None


def source_hashes():
    return {**base.source_hashes(),**{n:first.sha(Path(__file__).with_name(n)) for n in
            ("first_placement_extension_policy.py","run_first_placement_extension.py")}}


def freeze():
    d,bundle,old=base.freeze();initial=base.gate()
    require(not initial["qualified"],"Additional development not needed for qualified model")
    require(all(not (base.OUT/f"{s}{suffix}").exists() for s in ("confirmation","capacity_sensitivity") for suffix in (".json","_checkpoint.jsonl")),"Independent pool already accessed")
    path=base.OUT/"development.json";audit=first.load(base.OUT/"development_validation.json")
    require(audit["status"]=="passed" and audit["result_sha256"]==first.sha(path),"First development not authenticated")
    plan=dict(old,source_sha256=source_hashes(),first_round_protocol_sha256=first.sha(base.OUT/"protocol.json"),
              previous_development_sha256=audit["result_sha256"],previous_development_validation_sha256=first.sha(base.OUT/"development_validation.json"),
              previous_development_selection_sha256=first.sha(base.OUT/"selection.json"),initial_selection=initial["chosen"],
              rules={n:asdict(c) for n,c in RULES.items()},additional_rules=list(NEW),
              extension="First five development candidates had no qualified joint success. near_first/near_forecast first high matching gain 2.04pp but failed several quality guards; joint_confirm passed point quality, but new transfer decrease 1.31% and first high gain .18pp fell short. Before twelfth access add precisely two near-mode candidates on identical eleventh grid, retaining all previous results/thresholds. Hold incumbent placements, severe roster, score, aged/priority/match/group movement/first match constraints. Increase ordinary clinical admission cost slack to 600 absolute clinical anchor bound. Both use first-match-first lex and same assignment-dependent forecasts, same exact solver/recovery. Both use 4+6 paired forecast safety predicates. Strict variant requires original projected improvement in each batch. Neutral variant retains every safety condition and also permits lack of strict forecast improvement if exact high first or all first match improves or deterministic convex shortage strictly decreases. Apply frozen selection ranking across all seven, formal only selected plus six prior controls. No post-test tuning.")
    OUT.mkdir(exist_ok=True);path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)),"Extension protocol changed")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    v,c=first.load(OUT/"development_validation.json"),first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==first.sha(OUT/"development.json")
            and v["protocol_sha256"]==first.sha(OUT/"protocol.json") and v["selection_recomputed"]==c
            and v["selection_sha256"]==first.sha(OUT/"selection.json"),"Extension selection not verified")
    return c


def methods_for(stage):return (*CONTROLS,*RULES) if stage=="development" else (*CONTROLS,gate()["chosen"])


def init_worker():
    global MODEL
    base.init_worker();MODEL=base.MODEL


def run_trajectory(n,s,d):
    if n not in NEW:return base.run_trajectory(n,s,d)
    cfg=NEW[n];wait=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy=ExtensionPolicy(cfg,pressure_for(s,d),d,MODEL,wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0
    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        try:a=policy.decide(rows,zones,prev,M,admitted,t,arrivals)
        except RuntimeError as exc:raise AssertionError(f"Unresolved extension {n}, decision {t}: {exc}") from exc
        f=check_assignment(rows,zones,prev,M,a);guard,stats=dict(policy.last_audit),dict(policy.last_stats)
        loss=priority_cutoff(rows,zones,prev)[3]-f[1];require(loss==100*guard["raw_loss_score"],"Priority audit differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)});audits.append(dict(guard=guard,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start));return a
    r=simulate(s,decide,s["move_budget"],HIGH);require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Placement extension solver failure")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                        priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=n,**r))
    for k in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][k+"_steps"]=sum(a["solver_stats"][k] for a in audits)
    hs=[a["guard"]["placement"] for a in audits];alts=[h["alternate"] for h in hs if h["accepted"]]
    r["metrics"].update(placement_considered=sum(h["considered"] for h in hs),placement_accepted=len(alts),
                        roster_changes=sum(h["accepted"] and set(h["alternate"]["assignment"])!=set(h["anchor"]) for h in hs),
                        same_state_moves_saved=sum(x["anchor"]["R"]-x["R"] for x in alts),
                        same_state_first_high_gain=sum(x["high_first_matches"]-x["anchor"]["high_first_matches"] for x in alts),
                        same_state_first_gain=sum(x["first_matches"]-x["anchor"]["first_matches"] for x in alts),
                        same_state_shortage_gain=sum(x["anchor"]["shortage"]-x["shortage"] for x in alts),
                        forecast_rejections=sum(h["forecast_rejected"] for h in hs),
                        neutral_forecast_accepted=sum(h.get("forecast_neutral_used",False) and h["accepted"] for h in hs))
    r["group_metrics"]=group_metrics(s,r["trace"]);r["placement_metrics"]=first_placement_metrics(s,r["trace"])
    r["forecast_errors"]=forecast_errors(s,r["trace"]);base.add_recovery_counts(r)
    return r


def one_job(payload):
    rec,names,d=payload;return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def archive(items):
    old=first.load(base.OUT/"development.json");hashes={r["id"]:r["sha256"] for r in items}
    require(old["manifest"]["scenarios"]==hashes,"Archived development differs")
    refs={(r["scenario"],r["method"]):r for r in old["runs"]};require(len(refs)==len(items)*len(old["methods"]),"Archive incomplete")
    return refs


def run_stage(d,bundle,stage,workers,plan):
    dev=stage=="development";names=methods_for(stage)
    if not dev:require(first.sha(TEST)==plan["sealed_test_sha256"],"Twelfth seal differs")
    items=records_for(first.load(DEV if dev else TEST)["profiles"],d,stage,bundle)
    refs=archive(items) if dev else {};compute=tuple(NEW) if dev else names
    manifest=dict(protocol_sha256=first.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else first.sha(OUT/"selection.json"),methods=list(names),
                  scenarios={r["id"]:r["sha256"] for r in items},archived_controls=plan["previous_development_sha256"] if dev else None)
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing extension output differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Extension checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as pool:
        for f in as_completed([pool.submit(one_job,(rec,compute,d)) for rec in items if rec["id"] not in done]):
            sid,runs=f.result();done[sid]=runs;stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[]
    for rec in items:
        sid=rec["id"];lookup={r["method"]:r for r in done[sid]}
        runs.extend(refs[sid,n] if dev and n not in NEW else lookup[n] for n in names)
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,summary=first.summary(runs),
                                       group_summary=group_summary(runs),placement_summary=placement_summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def select(result,scenarios):
    """Reuse the frozen ranking with a scoped candidate registry."""
    original=base.RULES
    try:
        base.RULES=RULES
        return base.select(result,scenarios)
    finally:base.RULES=original


def main():
    p=ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);a=p.parse_args()
    d,bundle,plan=freeze()
    if a.stage=="select":
        from verify_first_placement_extension import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan);c=select(r,s);require(v["selection_recomputed"]==c,"Independent extension selection differs")
        first.save(OUT/"selection.json",c);v["selection_sha256"]=first.sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Chosen",c["chosen"],"qualified",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,{k:w for k,w in v.items() if k!="checks"},flush=True)
    elif a.stage=="verify":
        from verify_first_placement_extension import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan);stat=analyze(r,s,c)
            first.save(OUT/f"{stage}_validation.json",v);first.save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,bundle,a.stage,a.workers,plan)


if __name__=="__main__":main()
