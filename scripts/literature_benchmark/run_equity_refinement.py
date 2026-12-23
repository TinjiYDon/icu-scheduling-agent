"""Preselected group-aware clinical roster refinement, sealed tenth cohort."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
from time import perf_counter

import numpy as np

import run_churn_refinement as churn
from analyze_equity_groups import GROUPS, group_metrics, group_summary, paired_groups
from clinical_los_policy import visible_los
from equity_refinement_policy import EquityConfig, EquityPolicy
from evaluation import check_assignment, scenario_digest, score_at, simulate
from multistage_policy import visible_features
from run_stability_benchmark import HIGH, LOADS, make_scenario, pressure_for
from stability_model import priority_cutoff
from verify_experiment import require


first=churn.first
OUT=churn.OUT.parent/"icu_equity_refinement"
DEV=churn.TEST
TEST=OUT/"sealed_test_profiles.json"
BASE,PRIOR,CLINICAL=churn.CONTROLS
RISK="risk_face_all"
CONTROLS=(BASE,PRIOR,CLINICAL,RISK)
RULES={"exact_risk":EquityConfig(),"exact_penalty":EquityConfig(high_penalty=100000),
       "exact_lex":EquityConfig(lex_high=True),"credit25_risk":EquityConfig(25),
       "credit50_risk":EquityConfig(50),"credit50_lex":EquityConfig(50,lex_high=True)}
SPECS={"development":((40,80),tuple(range(280101,280113)),"equal",tuple(LOADS)),
       "confirmation":((40,80),tuple(range(300101,300125)),"equal",tuple(LOADS)),
       "capacity_sensitivity":((80,),tuple(range(310101,310109)),"proportional",("high","surge"))}
HIGH_MOVE_TARGET=.05
TOTAL_MOVE_RETAIN=.02
WAIT_RETAIN=.01
MATCH_MARGIN=-.005
MODEL=None


def source_hashes():
    files=("prepare_equity_cohort.py","equity_roster_solver.py","equity_refinement_policy.py",
           "analyze_equity_groups.py","run_equity_refinement.py")
    return {**churn.source_hashes(),**{n:first.sha(Path(__file__).with_name(n)) for n in files}}


def freeze():
    design,bundle,_=churn.freeze();original=churn.gate()
    require(original["chosen"]==RISK,"Prior risk policy changed")
    archived=churn.OUT/"confirmation.json";audit=first.load(churn.OUT/"confirmation_validation.json")
    require(audit["status"]=="passed" and audit["result_sha256"]==first.sha(archived),"Prior confirmation not authenticated")
    plan=dict(previous_protocol_sha256=first.sha(churn.OUT/"protocol.json"),previous_result_sha256=audit["result_sha256"],
              previous_selection_sha256=first.sha(churn.OUT/"selection.json"),previous_validation_sha256=first.sha(churn.OUT/"confirmation_validation.json"),
              development_cohort_sha256=first.sha(DEV),sealed_test_sha256=first.load(OUT/"cohort_audit.json")["files"]["sealed_test_profiles"]["sha256"],cohort_audit_sha256=first.sha(OUT/"cohort_audit.json"),
              prediction_selection_sha256=first.sha(churn.los.PREDICTION),source_sha256=source_hashes(),design=design,
              rules={n:asdict(cfg) for n,cfg in RULES.items()},stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
              controls=list(CONTROLS),margins=first.MARGINS,high_move_target=HIGH_MOVE_TARGET,total_move_retain=TOTAL_MOVE_RETAIN,
              wait_retain=WAIT_RETAIN,group_match_margin=MATCH_MARGIN,
              method="In each realized state use the frozen clinical fixed-roster action as feasible anchor, retain exactly its roster,R,D and priority score. Protect before-matched incumbents and every anchor-matched patient with max(initial,current)>=4. Cap current-high and protected-union physical moves separately at same-state anchor values. In zero-credit variants preserve both current-high and protected match counts exactly (complementary lower groups also exact). Credit variants allow at most one increased high/protected match per period, charging the corresponding lower-group loss separately to accrued lower occupancy budgets 25/50bp; zero borrowing. Minimize existing individual LOS exposure/repeated movement, or add high move penalty, or lex(current high moves,protected moves,risk). Accept only a strictly lower specified objective. Preserve the frozen prediction model, clinical primary rollout, zero queued mismatch rule and ordinary score and age constraints.",
              selection="Ninth cohort formerly confirmation, now development. 12 archived seed clusters, 96 identical scenarios; four controls reused by scenario digest, new trajectories computed. Point safeguards against clinical and prior risk in overall/heavy/surge; group matching each current/protected stratum relative to common clinical reference >=−0.5pp, movement rate current-high/protected <=1.05 risk and clinical in each scope. Primary surge severe rate reduction >=5% vs risk, total movement >=2% below clinical, wait advantage >=1% vs older fixed roster, ordinary-group match recovery >=0.5pp vs risk when risk below clinical by >=0.5pp, and both halves severe reduction nonnegative. Rank qualified, directional safe with retention, then safe, then exploratory by severe reduction, total movement retention, wait advantage and name. Keep best safe zero-credit and best safe credit separately if distinct. Freeze before tenth content access.",
              confirmation="192 paired tenth-cohort scenes with 24 fresh seed clusters, plus 16 proportional scenarios with eight separate seed clusters. All four earlier controls, selected and best zero/credit if distinct. Primary surge current-high movement superiority vs risk and >=5% point reduction; protected movement noninferiority vs clinical and risk; total movement superiority vs clinical, >=2% reduction and move-rate noninferiority vs risk; wait noninferior to clinical/risk and retained >=1% superiority vs older fixed; groups current and protected matching noninferior to common clinical (-0.5pp) in overall/heavy/surge. Ordinary match recovery rule evaluated when deficit exists. All nine prior quality gates relative to clinical and risk; earlier controls also reported. 50k seed-cluster paired bootstrap; subgroup rates per group-specific occupied patient-days, scenarios equal weight; no post-test reselection.")
    path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)),"Frozen equity protocol changed")
    else:first.save(path,plan)
    return design,bundle,plan


def gate():
    v=first.load(OUT/"development_validation.json");c=first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==first.sha(OUT/"development.json")
            and v["protocol_sha256"]==first.sha(OUT/"protocol.json") and v["selection_recomputed"]==c
            and v["selection_sha256"]==first.sha(OUT/"selection.json"),"Development selection not independently verified")
    return c


def methods_for(stage):
    if stage=="development":return (*CONTROLS,*RULES)
    c=gate()
    return tuple(dict.fromkeys(n for n in (*CONTROLS,c["chosen"],c["best_zero"],c["best_credit"]) if n))


def records_for(profiles,d,stage,bundle):
    visible=[dict(zone=p["zone"],scores=[p["scores"][0]],features=p["features"]) for p in profiles]
    knots,clinical=bundle.predict_curves(visible,mode="clinical");sk,score=bundle.predict_curves(visible,mode="score")
    require(np.array_equal(knots,sk) and knots[0]==0 and np.all(np.diff(knots)>0),"Invalid CDF grid")
    require(clinical.shape==score.shape==(len(profiles),len(knots)),"Missing forecasts")
    for curves in (clinical,score):
        require(np.all(np.isfinite(curves)) and np.all(curves[:,0]==0) and np.all(curves[:,-1]==1) and np.all(np.diff(curves,axis=1)>=-1e-12),"Invalid CDF")
    predicted={p["profile_id"]:(a.tolist(),b.tolist()) for p,a,b in zip(profiles,np.round(clinical,10),np.round(score,10))}
    require(len(predicted)==len(profiles),"Repeated cohort profiles")
    beds,seeds,layout,levels=SPECS[stage];items=[]
    for b in beds:
        for level in levels:
            for seed in seeds:
                s=make_scenario(profiles,d,seed=seed,beds=b,layout=layout,level=level);s["los_knots"]=knots.tolist()
                for p in s["patients"].values():p["clinical_cdf"],p["score_cdf"]=predicted[p["profile_id"]]
                items.append(dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return items


def archived_controls(items):
    previous=first.load(churn.OUT/"confirmation.json")
    want={r["id"]:r["sha256"] for r in items}
    require(all(previous["manifest"]["scenarios"].get(k)==v for k,v in want.items()),"Archived scenario differs")
    refs={(r["scenario"],r["method"]):r for r in previous["runs"] if r["scenario"] in want and r["method"] in CONTROLS}
    require(len(refs)==len(want)*len(CONTROLS),"Missing archived controls")
    return refs


def init_worker():
    global MODEL
    churn.init_worker();MODEL=churn.MODEL


def run_trajectory(name,s,d):
    if name in CONTROLS:
        r=churn.run_trajectory(name,s,d)
        return dict(r,group_metrics=group_metrics(s,r["trace"]))
    cfg=RULES[name];wait=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy=EquityPolicy(cfg,pressure_for(s,d),d,MODEL,wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        a=policy.decide(rows,zones,prev,M,admitted,t,arrivals);f=check_assignment(rows,zones,prev,M,a)
        g=dict(policy.last_audit);stats=dict(policy.last_stats);loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*g["raw_loss_score"] and sorted(set(a)-set(prev))==g["anchor_admissions"],"Clinical priority or roster differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        audits.append(dict(guard=g,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Equity solver failure")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                        priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=name,**r))
    for k in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][k+"_steps"]=sum(a["solver_stats"][k] for a in audits)
    r["metrics"].update(equity_considered=sum(a["guard"]["equity"]["considered"] for a in audits),
                        equity_accepted=sum(a["guard"]["equity"]["accepted"] for a in audits),
                        same_state_high_saved=-sum(a["guard"]["equity"]["high_moves_delta"] for a in audits),
                        same_state_protected_saved=-sum(a["guard"]["equity"]["protected_moves_delta"] for a in audits),
                        lower_match_loss=policy.lower_match_loss,unprotected_match_loss=policy.unprotected_match_loss)
    r["group_metrics"]=group_metrics(s,r["trace"])
    return r


def one_job(payload):
    rec,names,d=payload
    return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def run_stage(d,bundle,stage,workers,plan):
    names=methods_for(stage);dev=stage=="development"
    if not dev:require(first.sha(TEST)==plan["sealed_test_sha256"],"Sealed tenth cohort differs")
    items=records_for(first.load(DEV if dev else TEST)["profiles"],d,stage,bundle)
    controls=archived_controls(items) if dev else {}
    compute=tuple(n for n in names if not dev or n not in CONTROLS)
    manifest=dict(protocol_sha256=first.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else first.sha(OUT/"selection.json"),methods=list(names),
                  scenarios={r["id"]:r["sha256"] for r in items},archived_controls=plan["previous_result_sha256"] if dev else None)
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing equity result differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Equity checkpoint differs")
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
        for n in names:
            if dev and n in CONTROLS:
                r=controls[sid,n];runs.append(dict(r,group_metrics=group_metrics(rec["scenario"],r["trace"])))
            else:runs.append(lookup[n])
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,
                                       summary=first.summary(runs),group_summary=group_summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def scopes(result,scenarios):
    return churn.scopes(result,scenarios)


def select(result,scenarios):
    groups=scopes(result,scenarios);tables={label:first.summary(r) for label,(r,_) in groups.items()}
    gt={label:group_summary(r) for label,(r,_) in groups.items()};surge,ss=groups["surge"];seeds=sorted({s["seed"] for s in ss.values()})
    halves=[group_summary(first.subset(surge,ss,lambda s:s["seed"] in p)[0]) for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    wait="weighted_wait_h_per_applicant";moves="moves_per_100_patient_days";hm="current_high_move_rate";lm="current_lower_matching_rate"
    su,gs=tables["surge"],gt["surge"];candidates={}
    recovery_needed=gs[RISK][lm]<gs[CLINICAL][lm]+MATCH_MARGIN
    for n in RULES:
        checks={ref:{label:{**first.point_safeguards(t[n],t[ref]),"low_tail":t[n]["low_p90_wait_h"]-t[ref]["low_p90_wait_h"]<=1}
                     for label,t in tables.items()} for ref in (RISK,CLINICAL)}
        group_checks={label:{**{g+"_match":t[n][g+"_matching_rate"]>=t[CLINICAL][g+"_matching_rate"]+MATCH_MARGIN for g in GROUPS},
                              **{g+"_move_vs_"+ref:t[n][g+"_move_rate"]<=1.05*t[ref][g+"_move_rate"]
                                 for g in ("current_high","protected") for ref in (RISK,CLINICAL)}} for label,t in gt.items()}
        safe=all(all(c.values()) for scopes2 in checks.values() for c in scopes2.values()) and all(all(c.values()) for c in group_checks.values())
        high=1-gs[n][hm]/gs[RISK][hm];overall=1-su[n][moves]/su[CLINICAL][moves];w=1-su[n][wait]/su[PRIOR][wait]
        lower=gs[n][lm]-gs[RISK][lm];recovery=lower>=.005 if recovery_needed else lower>=MATCH_MARGIN
        half=[1-t[n][hm]/t[RISK][hm] for t in halves]
        candidates[n]=dict(safe=safe,checks=checks,group_checks=group_checks,high_move_reduction=high,total_move_reduction_vs_clinical=overall,
                           retained_wait_vs_prior=w,lower_match_change_vs_risk=lower,lower_recovery=recovery,half_high_moves=half,
                           qualified=safe and high>=HIGH_MOVE_TARGET and overall>=TOTAL_MOVE_RETAIN and w>=WAIT_RETAIN and recovery and min(half)>=0,
                           directional=safe and high>0 and overall>0 and w>=WAIT_RETAIN and recovery)
    def best(names,allow_unsafe=False):
        eligible=[n for n in names if candidates[n]["safe"]] or (list(names) if allow_unsafe else [])
        return max(eligible,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],candidates[n]["high_move_reduction"],
                           candidates[n]["total_move_reduction_vs_clinical"],candidates[n]["retained_wait_vs_prior"],n),default=None)
    chosen=best(RULES,True);zero=best([n for n,c in RULES.items() if not c.match_budget_bp]);credit=best([n for n,c in RULES.items() if c.match_budget_bp])
    return dict(chosen=chosen,best_zero=zero,best_credit=credit,qualified=candidates[chosen]["qualified"],
                candidates=candidates,tables=tables,group_tables=gt,recovery_needed=recovery_needed)


def analyze(result,scenarios,chosen):
    groups=scopes(result,scenarios);stats={};quality={};group_quality={}
    for label,(runs,ss) in groups.items():
        pairs={n:first.analyze_pair(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        gp={n:paired_groups(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        stats[label]=dict(summary=first.summary(runs),group_summary=group_summary(runs),comparisons=pairs,group_comparisons=gp)
        quality[label]={n:{**first.interval_safeguards(pairs[n]),"low_tail":pairs[n]["low_p90_wait_h"]["upper_95"]<=1} for n in CONTROLS}
        group_quality[label]={**{g+"_match":gp[CLINICAL][g+"_matching_rate"]["lower_95"]>=MATCH_MARGIN for g in GROUPS},
                              **{g+"_move_vs_"+ref:gp[ref][g+"_move_rate"]["ratio_upper_95"]<=1.05
                                 for g in ("current_high","protected") for ref in (RISK,CLINICAL)}}
    h=stats["surge"];pairs=h["comparisons"];gp=h["group_comparisons"];gs=h["group_summary"]
    high=gp[RISK]["current_high_move_rate"];total=pairs[CLINICAL]["moves_per_100_patient_days"]
    w=pairs[PRIOR]["weighted_wait_h_per_applicant"];lo=gp[RISK]["current_lower_matching_rate"]
    recovery_needed=gs[RISK]["current_lower_matching_rate"]<gs[CLINICAL]["current_lower_matching_rate"]+MATCH_MARGIN
    acceptance=dict(high_move_reduction=high["upper_95"]<0,practical_high=-high["difference"]>=HIGH_MOVE_TARGET*high["reference_mean"],
                    total_move_reduction=total["upper_95"]<0,retained_total_moves=-total["difference"]>=TOTAL_MOVE_RETAIN*total["reference_mean"],
                    retained_wait=w["upper_95"]<0 and -w["difference"]>=WAIT_RETAIN*w["reference_mean"],
                    lower_recovery_needed=recovery_needed,lower_match_recovered=(lo["difference"]>=.005 and lo["lower_95"]>0) if recovery_needed else lo["lower_95"]>=MATCH_MARGIN,
                    quality=quality,group_quality=group_quality)
    return dict(chosen=chosen,scopes=stats,acceptance=acceptance,seed_clusters=len({s["seed"] for s in scenarios.values()}),bootstrap_draws=50000)


def main():
    p=argparse.ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);a=p.parse_args()
    d,bundle,plan=freeze()
    if a.stage=="select":
        from verify_equity_refinement import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan);c=select(r,s);first.save(OUT/"selection.json",c)
        require(v["selection_recomputed"]==c,"Independent selection differs")
        v["selection_sha256"]=first.sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Equity selected",c["chosen"],"zero",c["best_zero"],"credit",c["best_credit"],"qualified",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,{k:x for k,x in v.items() if k not in ("checks","group_checks")},flush=True)
    elif a.stage=="verify":
        from verify_equity_refinement import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan);first.save(OUT/f"{stage}_validation.json",v)
            stat=analyze(r,s,c);first.save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,bundle,a.stage,a.workers,plan)


if __name__=="__main__":main()
