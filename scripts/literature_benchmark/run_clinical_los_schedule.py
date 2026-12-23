"""Paired scheduling experiment with independently fitted baseline LOS distributions."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, replace
import json
from pathlib import Path
from statistics import mean, stdev
from time import perf_counter

import numpy as np

import run_multistage_roster as prior
from clinical_los_model import load_bundle
from clinical_los_policy import ClinicalConfig, ClinicalRosterPolicy, visible_los
from evaluation import check_assignment, scenario_digest, score_at, simulate
from multistage_policy import visible_features
from run_stability_benchmark import HIGH, LOADS, make_scenario, pressure_for
from stability_model import priority_cutoff
from verify_experiment import require


first = prior.first
OUT = first.OUT.parent/"icu_los_research"
TRAIN = OUT/"train_profiles.json"
DEV = OUT/"dev_profiles.json"
TEST = OUT/"sealed_test_profiles.json"
PREDICTION = OUT/"prediction_selection.json"
BASE = first.BASE
REFERENCE = "locked_prior"
RULES = {
    "clinical_path_only": ClinicalConfig(anchor="prior"),
    "clinical_anchor_only": ClinicalConfig(horizon=0, variants=0),
    "clinical_locked_12": ClinicalConfig(cost_horizon=12),
    "clinical_locked_24": ClinicalConfig(cost_horizon=24),
    "clinical_locked_48": ClinicalConfig(cost_horizon=48),
    "score_locked_24": ClinicalConfig(anchor="score", forecast_mode="score"),
    "v2_locked_24": ClinicalConfig(anchor="v2", forecast_mode="v2"),
}
CANDIDATES = ("clinical_path_only", "clinical_locked_12", "clinical_locked_24", "clinical_locked_48")
SPECS = {
    "development": ((40,80), tuple(range(250101,250109)), "equal", tuple(LOADS)),
    "confirmation": ((40,80), tuple(range(260101,260125)), "equal", tuple(LOADS)),
    "capacity_sensitivity": ((80,), tuple(range(270101,270109)), "proportional", ("high","surge")),
}
WAIT_TARGET = .01
MODEL = None


def source_hashes():
    files = ("clinical_los_policy.py", "run_clinical_los_schedule.py", "prepare_los_cohorts.py",
             "clinical_los_model.py", "run_clinical_los_prediction.py", "multistage_roster_policy.py",
             "multistage_admission_refinement.py", "run_multistage_roster.py")
    return {**first.source_hashes(), **{n:first.sha(Path(__file__).with_name(n)) for n in files}}


def freeze():
    d,_,_=prior.freeze()
    bundle = load_bundle()
    choice = first.load(prior.OUT/"selection.json")
    require(choice["chosen"]==REFERENCE, "Previous fixed-roster reference changed")
    plan = dict(prior_protocol_sha256=first.sha(prior.OUT/"protocol.json"),
                prior_statistics_sha256=first.sha(prior.OUT/"confirmation_statistics.json"),
                prior_selection_sha256=first.sha(prior.OUT/"selection.json"),
                prediction_selection_sha256=first.sha(PREDICTION),
                train_sha256=first.sha(TRAIN), development_sha256=first.sha(DEV), sealed_test_sha256=first.sha(TEST),
                sources=source_hashes(), design=d,
                rules={n:asdict(cfg) for n,cfg in RULES.items()}, candidates=list(CANDIDATES),
                stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
                baseline=REFERENCE, original=BASE, margins=first.MARGINS, waiting_target=WAIT_TARGET,
                model="Baseline observed h24 clinical features predict potential residual service CDF on first six cohorts. Only current service age truncates survival; waiting age does not. The previous V2 score-path quantiles are transported to the personalized CDF for known patients; new simulated arrivals/score changes and continuation remain the prior models. Same roster exact anchor and pressure constraints; cost variants use weighted expected occupancy burden over 12/24/48 periods with prior age penalty.",
                selection="New seventh cohort development seeds after prediction model frozen. Select among 4 clinical MULTISTAGE arms. Require all/higher-load safety point gates, against BOTH old locked roster and strict single, ordinary P90 within +1h. Rank safe with >=1% heavy weighted waiting reduction and both halves positive first, then safe positive wait, then safe largest wait gain, else exploratory greatest wait gain. For ties prefer lower transfers then name. Anchor-only and equal-family score-only are diagnostic controls. No eighth predictions/outcomes read before verified selection; no post-test selection.",
                confirmation="192 paired scenes, 24 new seed clusters, two sizes and four loads, plus 16 proportional capacity heavy scenes. Primary comparison to locked_prior. Main selected arm, strict, locked_prior, same-model score-only arm with matched scheduling config, matched anchor-only arm (or prior wait anchor), and clinical rollout-only if distinct. 50k seed-cluster paired bootstrap. Require upper one-sided 95% weighted waiting diff <0, observed reduction >=1%, all nine safety bounds vs locked_prior and original strict. Move reduction examined separately. Report prediction accuracy independently. Test is conditional on new independent patient pool; no true request stream.")
    path = OUT/"schedule_protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)), "Frozen LOS scheduling protocol changed")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    validation = first.load(OUT/"development_validation.json")
    selection = first.load(OUT/"final_selection.json")
    require(validation["status"]=="passed" and validation["result_sha256"]==first.sha(OUT/"development.json")
            and validation["protocol_sha256"]==first.sha(OUT/"schedule_protocol.json")
            and validation["selection_recomputed"]==selection
            and validation["final_selection_sha256"]==first.sha(OUT/"final_selection.json")
            and selection["prediction_selection_sha256"]==first.sha(PREDICTION), "Development selection not independently validated")
    return selection


def config_for(name, selection=None):
    if name in RULES:
        return RULES[name]
    if selection is None:
        raise ValueError("Complementary controls require frozen selection")
    cfg = RULES[selection["chosen"]]
    if name == "matched_score":
        return replace(cfg, anchor="score" if cfg.anchor == "clinical" else cfg.anchor, forecast_mode="score")
    if name == "matched_anchor":
        return replace(cfg, horizon=0, variants=0)
    raise ValueError(name)


def methods_for(stage):
    if stage == "development":
        return (BASE, REFERENCE, *RULES)
    c = gate()
    anchor = "matched_anchor" if RULES[c["chosen"]].anchor=="clinical" else first.PRIOR_WAIT
    return tuple(dict.fromkeys((BASE, REFERENCE, c["chosen"], "matched_score", anchor, "clinical_path_only")))


def records_for(profiles, d, stage, bundle):
    # Predict from baseline only. Remove all labels/IDs from the interface used
    # for feature inference, retaining the baseline score as the one-score list.
    visible = [dict(zone=p["zone"], scores=[p["scores"][0]], features=p["features"]) for p in profiles]
    knots, clinical = bundle.predict_curves(visible, mode="clinical")
    score_knots, score = bundle.predict_curves(visible, mode="score")
    knots = np.asarray(knots)
    require(np.array_equal(knots,score_knots) and knots[0]==0 and np.all(np.diff(knots)>0), "LOS knots differ")
    require(clinical.shape==score.shape==(len(profiles),len(knots)), "Missing individual distributions")
    for curves in (clinical,score):
        require(np.all(np.isfinite(curves)) and np.all(curves[:,0]==0) and np.all(curves[:,-1]==1)
                and np.all(np.diff(curves,axis=1)>=-1e-12), "Invalid LOS probability curve")
    # Decimal canonicalization makes inference artifacts reproducible under
    # varying floating-point thread reduction order.
    predicted = {p["profile_id"]:(c.tolist(),b.tolist()) for p,c,b in zip(profiles,np.round(clinical,10),np.round(score,10))}
    require(len(predicted)==len(profiles), "Duplicate profiles")
    result=[]
    beds,seeds,layout,levels = SPECS[stage]
    for b in beds:
        for level in levels:
            for seed in seeds:
                s = make_scenario(profiles,d,seed=seed,beds=b,layout=layout,level=level)
                s["los_knots"] = knots.tolist()
                for patient in s["patients"].values():
                    patient["clinical_cdf"],patient["score_cdf"] = predicted[patient["profile_id"]]
                result.append(dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return result


def init_worker():
    global MODEL
    prior.init_worker();MODEL = prior.MODEL


def run_trajectory(name,s,d,config=None):
    if name in (BASE, REFERENCE, first.PRIOR_WAIT):
        return prior.run_trajectory(name,s,d,MODEL)
    cfg = config or config_for(name)
    old_wait = first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy = ClinicalRosterPolicy(cfg,pressure_for(s,d),d,MODEL,old_wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter()
        visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        a=policy.decide(rows,zones,prev,M,admitted,t,arrivals)
        f=check_assignment(rows,zones,prev,M,a);g=dict(policy.last_audit);stats=dict(policy.last_stats)
        loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*g["raw_loss_score"] and sorted(set(a)-set(prev))==g["anchor_admissions"],"Roster audit differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes)
        high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        audits.append(dict(guard=g,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Clinical LOS solver failure")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                        priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=name,**r))
    for key in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][key+"_steps"]=sum(a["solver_stats"][key] for a in audits)
    return r


def one_job(payload):
    rec,names,d,configs=payload
    return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d,configs.get(n))) for n in names]


def run_stage(d,bundle,stage,workers,plan):
    names=methods_for(stage)
    choice=None if stage=="development" else gate()
    path=DEV if stage=="development" else TEST
    items=records_for(first.load(path)["profiles"],d,stage,bundle)
    configs={n:config_for(n,choice) for n in names if n not in (BASE,REFERENCE,first.PRIOR_WAIT)}
    manifest=dict(protocol_sha256=first.sha(OUT/"schedule_protocol.json"),source_sha256=plan["sources"],
                  selection_sha256=None if choice is None else first.sha(OUT/"final_selection.json"),
                  methods=list(names), scenarios={r["id"]:r["sha256"] for r in items})
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing stage differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"LOS stage checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream, ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as executor:
        for f in as_completed([executor.submit(one_job,(rec,names,d,configs)) for rec in items if rec["id"] not in done]):
            sid,runs=f.result();done[sid]=runs
            stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[r for rec in items for r in done[rec["id"]]]
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,summary=first.summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def select(result,scenarios):
    heavy,hs=first.subset(result["runs"],scenarios,lambda s:s["level"] in ("high","surge"))
    whole,hm=first.summary(result["runs"]),first.summary(heavy)
    seeds=sorted({s["seed"] for s in hs.values()})
    parts=[first.summary(first.subset(heavy,hs,lambda s:s["seed"] in p)[0]) for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    lookup={(r["scenario"],r["method"]):r["metrics"] for r in heavy}
    metric="weighted_wait_h_per_applicant"
    candidates={}
    for n in CANDIDATES:
        checks={ref:{label:{**first.point_safeguards(t[n],t[ref]),"low_tail":t[n]["low_p90_wait_h"]-t[ref]["low_p90_wait_h"]<=1}
                     for label,t in (("overall",whole),("heavy",hm))} for ref in (BASE,REFERENCE)}
        safe=all(all(x.values()) for by_scope in checks.values() for x in by_scope.values())
        w=1-hm[n][metric]/hm[REFERENCE][metric]
        m=1-hm[n]["moves_per_100_patient_days"]/hm[REFERENCE]["moves_per_100_patient_days"]
        half=[1-x[n][metric]/x[REFERENCE][metric] for x in parts]
        diffs=[mean(lookup[sid,n][metric]-lookup[sid,REFERENCE][metric] for sid,s in hs.items() if s["seed"]==seed) for seed in seeds]
        candidates[n]=dict(safe=safe,checks=checks,wait_reduction=w,move_reduction=m,half_wait_reductions=half,
                           qualified=safe and w>=WAIT_TARGET and min(half)>0,directional=safe and w>0,
                           detectable_absolute_wait_h_24_clusters=2.49*stdev(diffs)/np.sqrt(24))
    names=list(CANDIDATES)
    chosen=max(names,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],candidates[n]["safe"],candidates[n]["wait_reduction"],candidates[n]["move_reduction"],n))
    return dict(chosen=chosen,qualified=candidates[chosen]["qualified"],candidates=candidates,overall=whole,heavy=hm,
                prediction_selection_sha256=first.sha(PREDICTION))


def analyze(result,scenarios,chosen):
    stats=first.analyze(result,scenarios,chosen)
    heavy=stats["heavy_comparisons"][REFERENCE]
    w=heavy["weighted_wait_h_per_applicant"];m=heavy["moves_per_100_patient_days"]
    def quality(comparison):
        return {**first.interval_safeguards(comparison),"low_tail":comparison["low_p90_wait_h"]["upper_95"]<=1}
    stats["incremental_acceptance"]=dict(waiting_reduction=w["upper_95"]<0,
        practical_wait=-w["difference"]>=WAIT_TARGET*w["reference_mean"],move_reduction=m["upper_95"]<0,
        move_noninferiority=m["ratio_upper_95"]<=first.MARGINS["move_ratio"],
        quality_overall=quality(stats["overall_comparisons"][REFERENCE]), quality_heavy=quality(heavy))
    return stats


def main():
    p=argparse.ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);args=p.parse_args()
    d,bundle,plan=freeze()
    if args.stage=="select":
        from verify_clinical_los_schedule import audit_stage
        r,s,report=audit_stage("development",d,bundle,plan)
        c=select(r,s);first.save(OUT/"final_selection.json",c)
        require(report["selection_recomputed"]==c,"Independent selection differs")
        report["final_selection_sha256"]=first.sha(OUT/"final_selection.json")
        first.save(OUT/"development_validation.json",report)
        print("LOS selected",c["chosen"],"qualified",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,v,flush=True)
    elif args.stage=="verify":
        from verify_clinical_los_schedule import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,report=audit_stage(stage,d,bundle,plan)
            first.save(OUT/f"{stage}_validation.json",report)
            stat=analyze(r,s,c);first.save(OUT/f"{stage}_statistics.json",stat)
            print(stage,stat["incremental_acceptance"],flush=True)
    else:run_stage(d,bundle,args.stage,args.workers,plan)


if __name__ == "__main__":main()
