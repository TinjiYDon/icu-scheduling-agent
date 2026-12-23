"""Group-safe near-roster placement refinement; sealed eleventh MIMIC cohort."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
from time import perf_counter

import numpy as np

import run_equity_refinement as equity
from analyze_equity_groups import GROUPS, group_metrics, group_summary, paired_groups
from balanced_refinement_policy import BalancedConfig, BalancedPolicy
from clinical_los_policy import visible_los
from evaluation import check_assignment, scenario_digest, score_at, simulate
from multistage_policy import visible_features
from run_stability_benchmark import HIGH, LOADS, make_scenario, pressure_for
from stability_model import priority_cutoff
from verify_experiment import require


first = equity.first
OUT = equity.OUT.parent/"icu_balanced_refinement"
DEV, TEST = equity.TEST, OUT/"sealed_test_profiles.json"
BASE, PRIOR, CLINICAL, RISK = equity.CONTROLS
EQUITY = "exact_penalty"
CONTROLS = (*equity.CONTROLS, EQUITY)
RULES = {"near0_future":BalancedConfig(0,"future"), "near100":BalancedConfig(100),
         "near300":BalancedConfig(300), "near300_future":BalancedConfig(300,"future"),
         "near300_return25":BalancedConfig(300,"future",25),
         "near300_confirm":BalancedConfig(300,"future",confirm=True)}
SPECS = {"development":((40,80),tuple(range(300101,300113)),"equal",tuple(LOADS)),
         "confirmation":((40,80),tuple(range(320101,320125)),"equal",tuple(LOADS)),
         "capacity_sensitivity":((80,),tuple(range(330101,330109)),"proportional",("high","surge"))}
HIGH_TARGET, MATCH_TARGET, NI_MATCH, NI_MOVE, WAIT_TARGET = .05,.005,-.005,1.05,.01
MODEL = None


def source_hashes():
    files = ("prepare_balanced_cohort.py","balanced_roster_solver.py","balanced_refinement_policy.py",
             "run_balanced_refinement.py")
    return {**equity.source_hashes(),**{name:first.sha(Path(__file__).with_name(name)) for name in files}}


def freeze():
    d,bundle,_ = equity.freeze()
    require(equity.gate()["chosen"]==EQUITY,"Previous group model differs")
    old = equity.OUT/"confirmation.json"
    audit = first.load(equity.OUT/"confirmation_validation.json")
    require(audit["status"]=="passed" and audit["result_sha256"]==first.sha(old),"Prior confirmation not authenticated")
    cohort = first.load(OUT/"cohort_audit.json")
    plan = dict(previous_protocol_sha256=first.sha(equity.OUT/"protocol.json"),
                previous_selection_sha256=first.sha(equity.OUT/"selection.json"),
                previous_result_sha256=audit["result_sha256"],
                previous_validation_sha256=first.sha(equity.OUT/"confirmation_validation.json"),
                development_cohort_sha256=first.sha(DEV), sealed_test_sha256=cohort["files"][TEST.stem]["sha256"],
                cohort_audit_sha256=first.sha(OUT/"cohort_audit.json"), source_sha256=source_hashes(), design=d,
                prediction_selection_sha256=first.sha(equity.churn.los.PREDICTION),
                rules={n:asdict(c) for n,c in RULES.items()},
                stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
                controls=list(CONTROLS),margins=first.MARGINS,high_target=HIGH_TARGET,match_target=MATCH_TARGET,
                move_ni=NI_MOVE,match_ni=NI_MATCH,wait_target=WAIT_TARGET,
                method="Reconstruct clinical multi-stage action and previous risk-face action in every realized state. Preserve severe admission roster and clinical matched protected identities, prior matched incumbents, maximal occupancy, cutoff and aged ordinary eligibility, no extra priority loss. Permit ordinary admission within fixed integer clinical price slack. Four current/initial-union movement caps relative to the same-state risk anchor separately; four match-count lower bounds relative to risk, with bounded ordinary and unprotected loss only in the deferral variant. Total mismatch bounded by risk and original allowance; at most one extra mismatch when accrued ordinary budgets permit, current transfers strictly decrease and spared movers have conditional six-period release probability at least .2. Solve exact lex(total moves,total mismatch,negative current-high matches,negative protected matches,forecast objective,admission cost,negative score). Future variant adds anticipated preferred-section vacancy and survival proxy and current-high new-placement mismatch cost. Accept strictly better than feasible risk anchor. Forecast-confirm variant further requires paired three-period continuation in 4 planning and 6 fresh validation worlds: original queue, high-wait, admission and total matching/movement guards, all four group movement counts nonincreasing, high/protected match rates nondecreasing, lower/ordinary match rates each no worse than .5pp, at least one improvement in total movement, high match or total match. At terminal no forecast guard. No future actual event used.",
                selection="Tenth cohort development 12 prior event clusters, 96 matching archived scenarios. Five controls reused exactly by scenario digest; six candidate rolling simulations freshly rerun. Point overall/heavy/surge safeguards vs clinical, risk, equity; all four group matches >= common clinical minus .5pp, all four group moves <=1.05 risk and equity. Primary surge: high move drop >=5% vs risk, high noninferior to equity; current lower and unprotected move <=risk and <=equity, high match gain >=.5pp vs equity and high match >=risk minus .5pp, total moves <=risk, wait advantage >=1% vs prior, both six-seed halves high reduction nonnegative and current lower movement nonincrease vs risk. Prefer qualified, then safe directional, then safe, otherwise exploratory; prioritize count of unmet primary and safeguard conditions then sum of normalized practical shortfalls and deterministic name. Keep only chosen for held-out comparison; no reselection on new cohort.",
                confirmation="192 new eleventh-cohort paired scenarios and 16 proportional-capacity sensitivity scenarios. Five prior control policies and selected candidate. 50,000 paired seed-cluster bootstrap. Primary surge high moves superiority and >=5% point reduction vs risk, grouped high movement NI vs equity; lower/ordinary movement point nonincrease and ratio NI upper <=1.05 vs risk and equity; high matching superiority and >=.5pp gain vs equity, high match vs risk NI as additional strict endpoint; total moves point nonincrease and ratio NI vs risk; wait retained superiority and >=1% point gain vs prior. All original ordinary safeguards and all four group matching NI vs clinical (-.5 pp), all four group movement NI vs risk/equity in overall/heavy/surge. Report each gate, no post-test adjustment.")
    path = OUT/"protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)),"Frozen balance protocol changed")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    v,c = first.load(OUT/"development_validation.json"),first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==first.sha(OUT/"development.json")
            and v["protocol_sha256"]==first.sha(OUT/"protocol.json") and v["selection_recomputed"]==c
            and v["selection_sha256"]==first.sha(OUT/"selection.json"),"Development selection not independently verified")
    return c


def methods_for(stage):
    return (*CONTROLS,*RULES) if stage=="development" else (*CONTROLS,gate()["chosen"])


def records_for(profiles,d,stage,bundle):
    data=[dict(zone=p["zone"],scores=[p["scores"][0]],features=p["features"]) for p in profiles]
    knots,clinical=bundle.predict_curves(data,mode="clinical");sk,score=bundle.predict_curves(data,mode="score")
    require(np.array_equal(knots,sk) and knots[0]==0 and np.all(np.diff(knots)>0),"Invalid CDF grid")
    for curves in (clinical,score):
        require(curves.shape==(len(profiles),len(knots)) and np.all(np.isfinite(curves)) and np.all(curves[:,0]==0)
                and np.all(curves[:,-1]==1) and np.all(np.diff(curves,axis=1)>=-1e-12),"Invalid conditional curves")
    pred={p["profile_id"]:(a.tolist(),b.tolist()) for p,a,b in zip(profiles,np.round(clinical,10),np.round(score,10))}
    require(len(pred)==len(profiles),"Repeated case profiles")
    beds,seeds,layout,levels=SPECS[stage];items=[]
    for b in beds:
        for level in levels:
            for seed in seeds:
                s=make_scenario(profiles,d,seed=seed,beds=b,layout=layout,level=level);s["los_knots"]=knots.tolist()
                for p in s["patients"].values():p["clinical_cdf"],p["score_cdf"]=pred[p["profile_id"]]
                items.append(dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return items


def archived_controls(items):
    old=first.load(equity.OUT/"confirmation.json");want={x["id"]:x["sha256"] for x in items}
    require(all(old["manifest"]["scenarios"].get(k)==v for k,v in want.items()),"Archived scenario differs")
    refs={(r["scenario"],r["method"]):r for r in old["runs"] if r["scenario"] in want and r["method"] in CONTROLS}
    require(len(refs)==len(want)*len(CONTROLS),"Archived controls incomplete")
    return refs


def init_worker():
    global MODEL
    equity.init_worker();MODEL=equity.MODEL


def run_trajectory(name,s,d):
    if name in CONTROLS:return equity.run_trajectory(name,s,d)
    cfg=RULES[name];wait=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy=BalancedPolicy(cfg,pressure_for(s,d),d,MODEL,wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0

    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        a=policy.decide(rows,zones,prev,M,admitted,t,arrivals);f=check_assignment(rows,zones,prev,M,a)
        guard=dict(policy.last_audit);stats=dict(policy.last_stats);loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*guard["raw_loss_score"],"Priority audit differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        audits.append(dict(guard=guard,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Balanced solver failure")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,
                        priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=name,**r))
    for k in ("validation_checked","validation_rejected","changed_vs_strict"):
        r["metrics"][k+"_steps"]=sum(a["solver_stats"][k] for a in audits)
    hs=[a["guard"]["balanced"] for a in audits];alts=[h["alternate"] for h in hs if h["accepted"]]
    r["metrics"].update(balanced_considered=sum(h["considered"] for h in hs),balanced_accepted=len(alts),
                        roster_changes=sum(h["accepted"] and set(h["alternate"]["assignment"])!=set(h["risk"]) for h in hs),
                        same_state_moves_saved=sum(x["anchor"]["R"]-x["R"] for x in alts),
                        same_state_high_saved=sum(x["anchor"]["high_moves"]-x["high_moves"] for x in alts),
                        same_state_lower_saved=sum(x["anchor"]["lower_moves"]-x["lower_moves"] for x in alts),
                        same_state_high_matches_gained=sum(x["high_matches"]-x["anchor"]["high_matches"] for x in alts),
                        lower_match_loss=policy.lower_loss,unprotected_match_loss=policy.unprotected_loss)
    r["group_metrics"]=group_metrics(s,r["trace"])
    return r


def one_job(payload):
    rec,names,d=payload
    return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def run_stage(d,bundle,stage,workers,plan):
    names=methods_for(stage);dev=stage=="development"
    if not dev:require(first.sha(TEST)==plan["sealed_test_sha256"],"Sealed case pool differs")
    items=records_for(first.load(DEV if dev else TEST)["profiles"],d,stage,bundle)
    controls=archived_controls(items) if dev else {}
    compute=tuple(n for n in names if not dev or n not in CONTROLS)
    manifest=dict(protocol_sha256=first.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else first.sha(OUT/"selection.json"),methods=list(names),
                  scenarios={r["id"]:r["sha256"] for r in items},archived_controls=plan["previous_result_sha256"] if dev else None)
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing balance result differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Balance checkpoint differs")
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
        runs.extend(controls[sid,n] if dev and n in CONTROLS else lookup[n] for n in names)
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,
                                       summary=first.summary(runs),group_summary=group_summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def scopes(result,scenarios):return equity.scopes(result,scenarios)


def select(result,scenarios):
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
        practical_shortfall=max(0,(HIGH_TARGET-high)/HIGH_TARGET)+max(0,-low/.05)+max(0,(MATCH_TARGET-hg)/MATCH_TARGET)+max(0,-total/.05)+max(0,(WAIT_TARGET-w)/WAIT_TARGET)
        candidates[n]=dict(safe=failed==0,checks=checks,group_checks=groups,failed_safeguards=failed,primary=primary,
                           failed_primary=sum(not v for v in primary.values()),practical_shortfall=practical_shortfall,
                           high_move_reduction=high,lower_move_reduction=low,high_match_gain=hg,total_move_reduction=total,
                           wait_reduction=w,half_high=hhalf,half_lower=lhalf,
                           qualified=failed==0 and all(primary.values()),directional=failed==0 and high>0 and low>=0 and hg>0 and w>=WAIT_TARGET)
    chosen=max(RULES,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],candidates[n]["safe"],
                                  -(candidates[n]["failed_primary"]+candidates[n]["failed_safeguards"]),
                                  -candidates[n]["practical_shortfall"],n))
    return dict(chosen=chosen,qualified=candidates[chosen]["qualified"],candidates=candidates,tables=tables,group_tables=group_tables)


def analyze(result,scenarios,chosen):
    stats={};quality={};group_quality={}
    for label,(runs,ss) in scopes(result,scenarios).items():
        pairs={n:first.analyze_pair(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        gp={n:paired_groups(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        stats[label]=dict(summary=first.summary(runs),group_summary=group_summary(runs),comparisons=pairs,group_comparisons=gp)
        quality[label]={n:{**first.interval_safeguards(pairs[n]),"low_tail":pairs[n]["low_p90_wait_h"]["upper_95"]<=1} for n in CONTROLS}
        group_quality[label]={**{g+"_match":gp[CLINICAL][g+"_matching_rate"]["lower_95"]>=NI_MATCH for g in GROUPS},
                              **{g+"_move_vs_"+ref:gp[ref][g+"_move_rate"]["ratio_upper_95"]<=NI_MOVE
                                 for g in GROUPS for ref in (RISK,EQUITY)}}
    s=stats["surge"];pairs,gp=s["comparisons"],s["group_comparisons"]
    high=gp[RISK]["current_high_move_rate"];match=gp[EQUITY]["current_high_matching_rate"]
    w=pairs[PRIOR]["weighted_wait_h_per_applicant"];moves=pairs[RISK]["moves_per_100_patient_days"]
    acceptance=dict(high_move_superior=high["upper_95"]<0,high_move_practical=-high["difference"]>=HIGH_TARGET*high["reference_mean"],
                    high_move_ni_equity=gp[EQUITY]["current_high_move_rate"]["ratio_upper_95"]<=NI_MOVE,
                    low_move_no_shift={g+"_vs_"+ref:gp[ref][g+"_move_rate"]["difference"]<=0 and gp[ref][g+"_move_rate"]["ratio_upper_95"]<=NI_MOVE
                                       for g in ("current_lower","unprotected") for ref in (RISK,EQUITY)},
                    high_match_superior=match["lower_95"]>0, high_match_practical=match["difference"]>=MATCH_TARGET,
                    high_match_ni_risk=gp[RISK]["current_high_matching_rate"]["lower_95"]>=NI_MATCH,
                    total_move_retain=moves["difference"]<=0 and moves["ratio_upper_95"]<=NI_MOVE,
                    wait_retain=w["upper_95"]<0 and -w["difference"]>=WAIT_TARGET*w["reference_mean"],
                    quality=quality,group_quality=group_quality)
    return dict(chosen=chosen,scopes=stats,acceptance=acceptance,seed_clusters=len({s["seed"] for s in scenarios.values()}),bootstrap_draws=50000)


def main():
    p=ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);a=p.parse_args()
    d,bundle,plan=freeze()
    if a.stage=="select":
        from verify_balanced_refinement import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan);c=select(r,s);require(v["selection_recomputed"]==c,"Independent selection differs")
        first.save(OUT/"selection.json",c);v["selection_sha256"]=first.sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Chosen",c["chosen"],"qualified",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,{k:w for k,w in v.items() if k not in ("checks","group_checks")},flush=True)
    elif a.stage=="verify":
        from verify_balanced_refinement import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan);stats=analyze(r,s,c)
            first.save(OUT/f"{stage}_validation.json",v);first.save(OUT/f"{stage}_statistics.json",stats);print(stage,stats["acceptance"],flush=True)
    else:run_stage(d,bundle,a.stage,a.workers,plan)


if __name__=="__main__":main()
