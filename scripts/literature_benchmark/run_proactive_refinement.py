"""Second development round on the same tenth cohort; test remains sealed."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
from time import perf_counter

import run_balanced_refinement as balance
from analyze_equity_groups import GROUPS,group_metrics,group_summary
from clinical_los_policy import visible_los
from evaluation import check_assignment, score_at, simulate
from multistage_policy import visible_features
from proactive_refinement_policy import ProactiveConfig, ProactivePolicy
from run_stability_benchmark import HIGH,pressure_for
from stability_model import priority_cutoff
from verify_experiment import require


first=balance.first
OUT=balance.OUT/"proactive"
DEV,TEST=balance.DEV,balance.TEST
BASE,PRIOR,CLINICAL,RISK,EQUITY=balance.CONTROLS
CONTROLS=balance.CONTROLS
NEW={"place100_dyn2":ProactiveConfig(100,"placement",2),
     "place300_dyn4":ProactiveConfig(300,"placement",4),
     "defer100_dyn2":ProactiveConfig(100,"deferral",2,100),
     "defer300_dyn4":ProactiveConfig(300,"deferral",4,150)}
RULES={**balance.RULES,**NEW}
SPECS=balance.SPECS
HIGH_TARGET,MATCH_TARGET,NI_MATCH,NI_MOVE,WAIT_TARGET=balance.HIGH_TARGET,balance.MATCH_TARGET,balance.NI_MATCH,balance.NI_MOVE,balance.WAIT_TARGET
MODEL=None
records_for=balance.records_for
scopes=balance.scopes
analyze=balance.analyze


def source_hashes():
    return {**balance.source_hashes(),**{n:first.sha(Path(__file__).with_name(n)) for n in
            ("balanced_proactive_solver.py","proactive_refinement_policy.py","run_proactive_refinement.py")}}


def freeze():
    d,bundle,prior=balance.freeze();initial=balance.gate()
    require(not initial["qualified"],"Second development not needed for a qualified first-round candidate")
    prior_result=balance.OUT/"development.json";prior_audit=first.load(balance.OUT/"development_validation.json")
    require(prior_audit["status"]=="passed" and prior_audit["result_sha256"]==first.sha(prior_result),"First development is unauthenticated")
    require(not (balance.OUT/"confirmation.json").exists() and not (balance.OUT/"confirmation_checkpoint.jsonl").exists()
            and not (balance.OUT/"capacity_sensitivity.json").exists() and not (balance.OUT/"capacity_sensitivity_checkpoint.jsonl").exists(),"First-round test already accessed")
    plan=dict(prior,previous_development_sha256=prior_audit["result_sha256"],
              previous_development_validation_sha256=first.sha(balance.OUT/"development_validation.json"),
              previous_development_selection_sha256=first.sha(balance.OUT/"selection.json"),
              first_round_protocol_sha256=first.sha(balance.OUT/"protocol.json"),source_sha256=source_hashes(),
              rules={n:asdict(c) for n,c in RULES.items()},additional_rules=list(NEW),
              initial_selection=initial["chosen"],initial_qualified=False,
              extension="Before eleventh cohort use, the 6 original development candidates did not meet the joint point gates. Preserve all original results and thresholds and add four mechanisms on the identical tenth cohort and seed grid: two dynamic destination-pressure objectives; two budgeted deferrals of high current-risk movers. Dynamic pressure is fixed from the visible risk action, observed pending and forecast arrivals and six-period releases per capacity, scaled 2/4. Penalize a protected mismatched patient's survival-weighted destination pressure, in addition to prior clinical exposure and prospective return risk; all four movement caps and four matching bounds. Deferral allows a high/union match loss at most one using accrued 100/150bp group-specific person-period credits; charge individual losses even if compensated within the group. Retain all risk-matched protected patients except already wrong-ward current-high incumbent scheduled to return to preference, stays at old bed, predicted six-period release >=.2. A protected individual loss, group high loss or extra D requires strict total and current-high movement savings, and protected spared risk movers meet release criterion. Low/ordinary matching loss budget zero. Permit one extra mismatch above original instantaneous limit only within the locked maximum and cumulative original 1% limit, no borrowing. High/ordinary roster membership, score and age safeguards retained; use six-period release proxy and exact lex objective. Selection and final bootstrap use unchanged first round point ranking and formal gates across all ten development candidates; replay only chosen plus five controls on sealed independent cohort.")
    OUT.mkdir(parents=True,exist_ok=True);path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)),"Frozen proactive protocol changed")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    v,c=first.load(OUT/"development_validation.json"),first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==first.sha(OUT/"development.json")
            and v["protocol_sha256"]==first.sha(OUT/"protocol.json") and v["selection_recomputed"]==c
            and v["selection_sha256"]==first.sha(OUT/"selection.json"),"Second development gate failed")
    return c


def methods_for(stage):return (*CONTROLS,*RULES) if stage=="development" else (*CONTROLS,gate()["chosen"])


def init_worker():
    global MODEL
    balance.init_worker();MODEL=balance.MODEL


def run_trajectory(name,s,d):
    if name not in NEW:return balance.run_trajectory(name,s,d)
    cfg=NEW[name];wait=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy=ProactivePolicy(cfg,pressure_for(s,d),d,MODEL,wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0
    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        a=policy.decide(rows,zones,prev,M,admitted,t,arrivals);f=check_assignment(rows,zones,prev,M,a)
        g=dict(policy.last_audit);stats=dict(policy.last_stats);loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*g["raw_loss_score"],"Priority audit differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        audits.append(dict(guard=g,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a
    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Proactive solver failure")
    for s0,a in zip(r["trace"],audits):s0.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                        priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=name,**r))
    for k in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][k+"_steps"]=sum(a["solver_stats"][k] for a in audits)
    hs=[a["guard"]["proactive"] for a in audits];alts=[h["alternate"] for h in hs if h["accepted"]]
    r["metrics"].update(proactive_considered=sum(h["considered"] for h in hs),proactive_accepted=len(alts),
                        roster_changes=sum(h["accepted"] and set(h["alternate"]["assignment"])!=set(h["risk"]) for h in hs),
                        same_state_moves_saved=sum(x["anchor"]["R"]-x["R"] for x in alts),
                        same_state_high_saved=sum(x["anchor"]["high_moves"]-x["high_moves"] for x in alts),
                        same_state_lower_saved=sum(x["anchor"]["lower_moves"]-x["lower_moves"] for x in alts),
                        same_state_high_matches_gained=sum(x["high_matches"]-x["anchor"]["high_matches"] for x in alts),
                        deferred_high=sum(len(h["deferred_high"]) for h in hs),
                        group_match_loss=dict(policy.match_loss))
    r["group_metrics"]=group_metrics(s,r["trace"])
    return r


def one_job(payload):
    rec,names,d=payload;return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def archive(items):
    old=first.load(balance.OUT/"development.json");hashes={r["id"]:r["sha256"] for r in items}
    require(old["manifest"]["scenarios"]==hashes,"Development scenario identity changed")
    refs={(r["scenario"],r["method"]):r for r in old["runs"]};require(len(refs)==len(items)*len(old["methods"]),"Archived development incomplete")
    return refs


def run_stage(d,bundle,stage,workers,plan):
    dev=stage=="development";names=methods_for(stage)
    if not dev:require(first.sha(TEST)==plan["sealed_test_sha256"],"Eleventh seal differs")
    items=records_for(first.load(DEV if dev else TEST)["profiles"],d,stage,bundle)
    refs=archive(items) if dev else {};compute=tuple(NEW) if dev else names
    manifest=dict(protocol_sha256=first.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else first.sha(OUT/"selection.json"),methods=list(names),
                  scenarios={r["id"]:r["sha256"] for r in items},archived_controls=plan["previous_development_sha256"] if dev else None)
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing proactive output differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Proactive checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as pool:
        for future in as_completed([pool.submit(one_job,(rec,compute,d)) for rec in items if rec["id"] not in done]):
            sid,runs=future.result();done[sid]=runs;stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[]
    for rec in items:
        sid=rec["id"];lookup={r["method"]:r for r in done[sid]}
        runs.extend(refs[sid,n] if dev and n not in NEW else lookup[n] for n in names)
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,
                                       summary=first.summary(runs),group_summary=group_summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def select(result,scenarios):
    """Apply the frozen first-round ranking to all ten candidates."""
    parts=scopes(result,scenarios);tables={k:first.summary(v[0]) for k,v in parts.items()}
    group_tables={k:group_summary(v[0]) for k,v in parts.items()};surge,ss=parts["surge"]
    seeds=sorted({s["seed"] for s in ss.values()});halves=[group_summary(first.subset(surge,ss,lambda s:s["seed"] in p)[0])
        for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    hm,lm,match="current_high_move_rate","current_lower_move_rate","current_high_matching_rate"
    wait,moves="weighted_wait_h_per_applicant","moves_per_100_patient_days"
    su,sg=tables["surge"],group_tables["surge"];candidates={}
    for n in RULES:
        checks={ref:{k:{**first.point_safeguards(t[n],t[ref]),"low_tail":t[n]["low_p90_wait_h"]-t[ref]["low_p90_wait_h"]<=1}
                     for k,t in tables.items()} for ref in (CLINICAL,RISK,EQUITY)}
        groups={k:{**{g+"_match":t[n][g+"_matching_rate"]>=t[CLINICAL][g+"_matching_rate"]+NI_MATCH for g in GROUPS},
                   **{g+"_move_vs_"+ref:t[n][g+"_move_rate"]<=NI_MOVE*t[ref][g+"_move_rate"]
                      for g in GROUPS for ref in (RISK,EQUITY)}} for k,t in group_tables.items()}
        failed=sum(not v for b in checks.values() for c in b.values() for v in c.values())+sum(not v for c in groups.values() for v in c.values())
        high=1-sg[n][hm]/sg[RISK][hm];low=1-sg[n][lm]/sg[RISK][lm]
        hg=sg[n][match]-sg[EQUITY][match];high_ni=sg[n][hm]<=NI_MOVE*sg[EQUITY][hm]
        total=1-su[n][moves]/su[RISK][moves];w=1-su[n][wait]/su[PRIOR][wait]
        hhalf=[1-h[n][hm]/h[RISK][hm] for h in halves];lhalf=[1-h[n][lm]/h[RISK][lm] for h in halves]
        primary=dict(high=high>=HIGH_TARGET,high_equity=high_ni,
                     lower=all(sg[n][g+"_move_rate"]<=sg[ref][g+"_move_rate"] for g in ("current_lower","unprotected") for ref in (RISK,EQUITY)),
                     high_match=hg>=MATCH_TARGET,high_match_risk=sg[n][match]>=sg[RISK][match]+NI_MATCH,total=total>=0,wait=w>=WAIT_TARGET,
                     halves=min(hhalf)>=0 and min(lhalf)>=0)
        shortfall=max(0,(HIGH_TARGET-high)/HIGH_TARGET)+max(0,-low/.05)+max(0,(MATCH_TARGET-hg)/MATCH_TARGET)+max(0,-total/.05)+max(0,(WAIT_TARGET-w)/WAIT_TARGET)
        candidates[n]=dict(safe=failed==0,checks=checks,group_checks=groups,failed_safeguards=failed,primary=primary,
                           failed_primary=sum(not v for v in primary.values()),practical_shortfall=shortfall,
                           high_move_reduction=high,lower_move_reduction=low,high_match_gain=hg,total_move_reduction=total,
                           wait_reduction=w,half_high=hhalf,half_lower=lhalf,
                           qualified=failed==0 and all(primary.values()),directional=failed==0 and high>0 and low>=0 and hg>0 and w>=WAIT_TARGET)
    chosen=max(RULES,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],candidates[n]["safe"],
                                  -(candidates[n]["failed_primary"]+candidates[n]["failed_safeguards"]),
                                  -candidates[n]["practical_shortfall"],n))
    return dict(chosen=chosen,qualified=candidates[chosen]["qualified"],candidates=candidates,tables=tables,group_tables=group_tables)


def main():
    p=ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);a=p.parse_args()
    d,bundle,plan=freeze()
    if a.stage=="select":
        from verify_proactive_refinement import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan);c=select(r,s);require(v["selection_recomputed"]==c,"Independent second selection differs")
        first.save(OUT/"selection.json",c);v["selection_sha256"]=first.sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Chosen",c["chosen"],"qualified",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,{k:w for k,w in v.items() if k not in ("checks","group_checks")},flush=True)
    elif a.stage=="verify":
        from verify_proactive_refinement import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan);stats=analyze(r,s,c)
            first.save(OUT/f"{stage}_validation.json",v);first.save(OUT/f"{stage}_statistics.json",stats);print(stage,stats["acceptance"],flush=True)
    else:run_stage(d,bundle,a.stage,a.workers,plan)


if __name__=="__main__":main()
