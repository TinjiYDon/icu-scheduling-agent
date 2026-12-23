"""Pressure-sensitive churn refinement with a sealed ninth MIMIC cohort."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

import numpy as np

import run_clinical_los_schedule as los
from churn_refinement_policy import ChurnConfig, ChurnPolicy
from clinical_los_policy import visible_los
from evaluation import check_assignment, scenario_digest, score_at, simulate
from multistage_policy import visible_features
from run_stability_benchmark import HIGH, LOADS, make_scenario, pressure_for
from stability_model import priority_cutoff
from verify_experiment import require


first=los.first
OUT=los.OUT.parent/"icu_churn_refinement"
DEV=los.TEST
TEST=OUT/"sealed_test_profiles.json"
BASE=los.BASE
PRIOR=los.REFERENCE
CLINICAL="clinical_locked_48"
CONTROLS=(BASE,PRIOR,CLINICAL)
RULES={"defer_20":ChurnConfig(20),"defer_35":ChurnConfig(35),"defer_50":ChurnConfig(50),
       "defer_35_confirm":ChurnConfig(35,confirm=True),"defer_50_window":ChurnConfig(50,confirm=True,window=True),
       "defer_50_release":ChurnConfig(50,release_horizon=3,release_min=.20),"risk_face_all":ChurnConfig(0,same_face_all=True),
       "risk_face_dynamic":ChurnConfig(0,same_face_all=True,dynamic_risk=True),
       "near_roster_250":ChurnConfig(0,admission_epsilon=250),"near_roster_500":ChurnConfig(0,admission_epsilon=500)}
SPECS={"development":((40,80),tuple(range(260101,260113)),"equal",tuple(LOADS)),
       "confirmation":((40,80),tuple(range(280101,280125)),"equal",tuple(LOADS)),
       "capacity_sensitivity":((80,),tuple(range(290101,290109)),"proportional",("high","surge"))}
MOVE_TARGET=.03
RETAIN_WAIT=.01
MODEL=None


def source_hashes():
    files=("prepare_churn_cohort.py","diagnose_churn_refinement.py","churn_roster_solver.py","churn_admission_solver.py","churn_refinement_policy.py","run_churn_refinement.py")
    return {**los.source_hashes(),**{n:first.sha(Path(__file__).with_name(n)) for n in files}}


def freeze():
    d,bundle,_=los.freeze();c=los.gate()
    require(c["chosen"]==CLINICAL,"Clinical reference differs")
    audited=first.load(los.OUT/"confirmation_validation.json")
    archived=los.OUT/"confirmation.json"
    require(audited["status"]=="passed" and audited["result_sha256"]==first.sha(archived),"Previous confirmation not authenticated")
    plan=dict(previous_protocol_sha256=first.sha(los.OUT/"schedule_protocol.json"),
              previous_selection_sha256=first.sha(los.OUT/"final_selection.json"),
              previous_result_sha256=audited["result_sha256"],previous_validation_sha256=first.sha(los.OUT/"confirmation_validation.json"),
              prediction_selection_sha256=first.sha(los.PREDICTION),diagnosis_sha256=first.sha(OUT/"diagnosis.json"),source_sha256=source_hashes(),design=d,
              development_cohort_sha256=first.sha(DEV),sealed_test_sha256=first.sha(TEST),cohort_audit_sha256=first.sha(OUT/"cohort_audit.json"),
              rules={n:asdict(cfg) for n,cfg in RULES.items()},stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
              controls=list(CONTROLS),margins=first.MARGINS,move_target=MOVE_TARGET,retain_wait_target=RETAIN_WAIT,
              method="Compute the previous clinical multi-stage action in each realized state. Queued-only deferral variants keep its full admission roster, already matched incumbents' beds, any severe matched patient, occupancy and move cap. At most one extra mismatch against the clinical default and at most one regret point above strict D* per decision, bounded by original global 1% and accrued queued occupancy sub-budget 20/35/50bp. Never choose unless current transfers strictly decrease. The new exact solver also considers predicted restricted 24h mismatch exposure and repeat/recent moves after lex R,D. Confirm variant further requires independent 4+6 worlds strictly lower projected total moves, wait/high/admissions guards and forecast mismatch increment limited to proposed current extra plus old .25pp margin. Release variant requires every actually spared incumbent has >=20% predicted release in three periods. Window variant reserves three accrued credits, predicts up to two further budgeted deferrals under visible-state prior continuation and mandatory restoration period within horizon; independent total-move improvement, additional forecast mismatch <=2.5 person-periods, existing waiting/priority guards. During realized window at most 2 further direct deferrals (ledger enforced) then cooldown, stop when no longer eligible. Zero-budget risk-face variants use all states with an allocation opportunity and exact identical R,D to minimize clinical mismatch exposure and repeated moves, fixed roster. Dynamic variant additionally uses ward-specific current remaining applicants plus expected six-period arrivals less conditional releases from the default placement, normalized by ward capacity, clipped integer pressure. Near-roster variants instead keep all old score/severe/aged constraints and zero extra mismatch, permit ordinary admissions within 250/500 integer units of optimal clinical cost, require fewer current moves. Queue status observed, no true load label.",
              development="Previously evaluated eighth batch now development. Use 12 predefined seed clusters from the authenticated prior confirmation (96 scenarios); reuse only three verified controls on exactly the same scenario hashes. Candidate trajectories newly run. All and high+surge and SURGE scopes point quality versus three controls, target surge transfer rate at least 3% below preceding clinical model, keep >=1% weighted wait superiority versus old fixed roster, each half nonnegative transfer gain. Prefer qualified; otherwise safe positive movement with retained waiting, then safe movement; choose greatest surge move reduction, wait gain as tie. Keep strongest feasible budgeted and zero-budget variants separately; never access ninth content before audit+selection.",
              confirmation="192 fresh paired scenes, 24 independent event seed clusters, 16 proportional sensitivity scenes (same ninth patient pool, new 8 seeds). Confirm chosen, three controls and best safe budgeted/zero-budget as distinct. Primary surge endpoint transfer superiority (one-sided 95% upper<0, >=3% point reduction vs clinical) AND weighted waiting noninferior (upper<=+.10h vs clinical) AND retained waiting gain >=1%, upper<0 vs old fixed; nine quality conditions for overall, heavy and surge against all three; report if any fail. Secondary test move reduction vs old fixed to determine whether surge increase genuinely reversed. 50k paired cluster bootstrap; all scopes and controls reported. No post-test tuning.")
    path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)),"Frozen churn protocol changed")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    v=first.load(OUT/"development_validation.json");c=first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==first.sha(OUT/"development.json")
            and v["protocol_sha256"]==first.sha(OUT/"protocol.json") and v["selection_recomputed"]==c
            and v["selection_sha256"]==first.sha(OUT/"selection.json"),"Development selection not independently verified")
    return c


def methods_for(stage):
    if stage=="development":return (*CONTROLS,*RULES)
    c=gate()
    return tuple(dict.fromkeys(n for n in (*CONTROLS,c["chosen"],c["best_budgeted"],c["best_zero"]) if n))


def records_for(profiles,d,stage,bundle):
    visible=[dict(zone=p["zone"],scores=[p["scores"][0]],features=p["features"]) for p in profiles]
    knots,clinical=bundle.predict_curves(visible,mode="clinical");score_knots,score=bundle.predict_curves(visible,mode="score")
    require(np.array_equal(knots,score_knots) and knots[0]==0 and np.all(np.diff(knots)>0),"Invalid CDF grid")
    require(clinical.shape==score.shape==(len(profiles),len(knots)),"Missing forecasts")
    for curves in (clinical,score):require(np.all(np.isfinite(curves)) and np.all(curves[:,0]==0) and np.all(curves[:,-1]==1) and np.all(np.diff(curves,axis=1)>=-1e-12),"Invalid CDF")
    predicted={p["profile_id"]:(a.tolist(),b.tolist()) for p,a,b in zip(profiles,np.round(clinical,10),np.round(score,10))}
    require(len(predicted)==len(profiles),"Duplicate cohort profiles")
    beds,seeds,layout,levels=SPECS[stage];items=[]
    for b in beds:
        for level in levels:
            for seed in seeds:
                s=make_scenario(profiles,d,seed=seed,beds=b,layout=layout,level=level);s["los_knots"]=knots.tolist()
                for p in s["patients"].values():p["clinical_cdf"],p["score_cdf"]=predicted[p["profile_id"]]
                items.append(dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return items


def archived_controls(items):
    old=first.load(los.OUT/"confirmation.json")
    want={r["id"]:r["sha256"] for r in items}
    require(all(old["manifest"]["scenarios"].get(k)==v for k,v in want.items()),"Archived control scenario differs")
    controls={}
    for r in old["runs"]:
        if r["scenario"] in want and r["method"] in CONTROLS:controls[r["scenario"],r["method"]]=r
    require(len(controls)==len(want)*len(CONTROLS),"Archived controls incomplete")
    return controls


def init_worker():
    global MODEL
    los.init_worker();MODEL=los.MODEL


def run_trajectory(name,s,d):
    if name in CONTROLS:
        return los.run_trajectory(name,s,d,los.RULES.get(name))
    cfg=RULES[name];wait=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy=ChurnPolicy(cfg,pressure_for(s,d),d,MODEL,wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        a=policy.decide(rows,zones,prev,M,admitted,t,arrivals);f=check_assignment(rows,zones,prev,M,a)
        g=dict(policy.last_audit);stats=dict(policy.last_stats);loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*g["raw_loss_score"],"Priority audit differs")
        if cfg.admission_epsilon is None:require(sorted(set(a)-set(prev))==g["anchor_admissions"],"Fixed roster changed")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        audits.append(dict(guard=g,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Churn solver failure")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                        priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=name,**r))
    for k in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][k+"_steps"]=sum(a["solver_stats"][k] for a in audits)
    r["metrics"].update(queue_regret=policy.queue_regret,queue_occupied=policy.queue_occupied,
        churn_considered_steps=sum(a["guard"]["churn"]["considered"] for a in audits),
        churn_accepted_steps=sum(a["guard"]["churn"]["accepted"] for a in audits),
        churn_saved_moves=sum(a["guard"]["churn"]["saved_moves"] for a in audits),
        churn_roster_changes=sum(a["guard"]["churn"]["roster_changed"] for a in audits))
    return r


def one_job(payload):
    rec,names,d=payload
    return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def run_stage(d,bundle,stage,workers,plan):
    names=methods_for(stage);is_dev=stage=="development"
    items=records_for(first.load(DEV if is_dev else TEST)["profiles"],d,stage,bundle)
    controls=archived_controls(items) if is_dev else {}
    compute=tuple(n for n in names if not is_dev or n not in CONTROLS)
    manifest=dict(protocol_sha256=first.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if is_dev else first.sha(OUT/"selection.json"),methods=list(names),
                  scenarios={r["id"]:r["sha256"] for r in items},archived_controls=plan["previous_result_sha256"] if is_dev else None)
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing churn result differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Churn checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as executor:
        for f in as_completed([executor.submit(one_job,(rec,compute,d)) for rec in items if rec["id"] not in done]):
            sid,runs=f.result();done[sid]=runs;stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[]
    for rec in items:
        sid=rec["id"];lookup={r["method"]:r for r in done[sid]}
        runs.extend(controls[sid,n] if is_dev and n in CONTROLS else lookup[n] for n in names)
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,summary=first.summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def scopes(result,scenarios):
    return {"overall":(result["runs"],scenarios),"heavy":first.subset(result["runs"],scenarios,lambda s:s["level"] in ("high","surge")),
            "surge":first.subset(result["runs"],scenarios,lambda s:s["level"]=="surge")}


def select(result,scenarios):
    groups=scopes(result,scenarios);tables={label:first.summary(runs) for label,(runs,_) in groups.items()}
    surge,ss=groups["surge"];su=tables["surge"];seeds=sorted({s["seed"] for s in ss.values()})
    halves=[first.summary(first.subset(surge,ss,lambda s:s["seed"] in p)[0]) for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    wait="weighted_wait_h_per_applicant";moves="moves_per_100_patient_days";candidates={}
    for n in RULES:
        checks={ref:{label:{**first.point_safeguards(t[n],t[ref]),"low_tail":t[n]["low_p90_wait_h"]-t[ref]["low_p90_wait_h"]<=1}
                     for label,t in tables.items()} for ref in CONTROLS}
        safe=all(all(c.values()) for ss2 in checks.values() for c in ss2.values())
        m=1-su[n][moves]/su[CLINICAL][moves];w=1-su[n][wait]/su[PRIOR][wait]
        half=[1-t[n][moves]/t[CLINICAL][moves] for t in halves]
        candidates[n]=dict(safe=safe,checks=checks,move_reduction=m,wait_vs_prior=w,
                           wait_difference_clinical=su[n][wait]-su[CLINICAL][wait],half_moves=half,
                           qualified=safe and m>=MOVE_TARGET and w>=RETAIN_WAIT and min(half)>=0,
                           directional=safe and m>0 and w>=RETAIN_WAIT)
    def best(names,allow_unsafe=False):
        eligible=[n for n in names if candidates[n]["safe"]] or (list(names) if allow_unsafe else [])
        return max(eligible,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],candidates[n]["move_reduction"],candidates[n]["wait_vs_prior"],n),default=None)
    chosen=best(RULES,True);budgeted=best([n for n,c in RULES.items() if c.queue_budget_bp>0]);zero=best([n for n,c in RULES.items() if c.queue_budget_bp==0])
    return dict(chosen=chosen,best_budgeted=budgeted,best_zero=zero,qualified=candidates[chosen]["qualified"],candidates=candidates,tables=tables)


def analyze(result,scenarios,chosen):
    groups=scopes(result,scenarios);stats={};quality={}
    for label,(runs,ss) in groups.items():
        pairs={n:first.analyze_pair(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        stats[label]=dict(summary=first.summary(runs),comparisons=pairs)
        quality[label]={n:{**first.interval_safeguards(pairs[n]),"low_tail":pairs[n]["low_p90_wait_h"]["upper_95"]<=1} for n in CONTROLS}
    h=stats["surge"]["comparisons"];w=h[CLINICAL]["weighted_wait_h_per_applicant"];m=h[CLINICAL]["moves_per_100_patient_days"];old=h[PRIOR]["weighted_wait_h_per_applicant"];old_m=h[PRIOR]["moves_per_100_patient_days"]
    acceptance=dict(surge_move_reduction=m["upper_95"]<0,practical_moves=-m["difference"]>=MOVE_TARGET*m["reference_mean"],
                    preserved_wait=w["upper_95"]<=first.MARGINS["overall_wait"],retained_wait_advantage=old["upper_95"]<0 and -old["difference"]>=RETAIN_WAIT*old["reference_mean"],
                    reversed_surge_increase=old_m["upper_95"]<0,quality=quality)
    by_load={}
    for level in sorted({s["level"] for s in scenarios.values()}):
        runs,ss=first.subset(result["runs"],scenarios,lambda s:s["level"]==level)
        by_load[level]=dict(summary=first.summary(runs),comparisons={n:first.analyze_pair(runs,ss,chosen,n) for n in CONTROLS})
    return dict(chosen=chosen,scopes=stats,acceptance=acceptance,by_load=by_load,seed_clusters=len({s["seed"] for s in scenarios.values()}),bootstrap_draws=50000)


def main():
    p=argparse.ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);a=p.parse_args()
    d,bundle,plan=freeze()
    if a.stage=="select":
        from verify_churn_refinement import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan);c=select(r,s);first.save(OUT/"selection.json",c)
        require(v["selection_recomputed"]==c,"Independent selection differs")
        v["selection_sha256"]=first.sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Churn selected",c["chosen"],"budgeted",c["best_budgeted"],"zero",c["best_zero"],"qualified",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,v,flush=True)
    elif a.stage=="verify":
        from verify_churn_refinement import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan);first.save(OUT/f"{stage}_validation.json",v)
            stat=analyze(r,s,c);first.save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,bundle,a.stage,a.workers,plan)


if __name__=="__main__":main()
