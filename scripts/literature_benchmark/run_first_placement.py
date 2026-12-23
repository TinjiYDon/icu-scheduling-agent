"""Admission-focused prospective ward assignment, sealed twelfth cohort."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor,as_completed
from dataclasses import asdict
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

import numpy as np
import run_proactive_refinement as prior
from analyze_equity_groups import GROUPS,group_metrics,group_summary,paired_groups
from analyze_first_placement import first_placement_metrics,placement_summary,paired_placement
from first_placement_policy import PlacementConfig,PlacementPolicy
from placement_forecast import forecast_errors
from clinical_los_policy import visible_los
from evaluation import check_assignment,scenario_digest,score_at,simulate
from multistage_policy import visible_features
from run_stability_benchmark import HIGH,LOADS,make_scenario,pressure_for
from stability_model import priority_cutoff
from verify_experiment import require

first=prior.first
OUT=prior.balance.OUT.parent/"icu_placement_refinement"
DEV,TEST=prior.TEST,OUT/"sealed_test_profiles.json"
BASE,PRIOR,CLINICAL,RISK,EQUITY=prior.CONTROLS
LATEST="place300_dyn4"
CONTROLS=(*prior.CONTROLS,LATEST)
RULES={"fixed_first":PlacementConfig("fixed"),"near_first":PlacementConfig("near"),
       "near_forecast":PlacementConfig("near","forecast"),"joint_forecast":PlacementConfig("joint","forecast"),
       "joint_confirm":PlacementConfig("joint","forecast",confirm=True)}
SPECS={"development":((40,80),tuple(range(320101,320113)),"equal",tuple(LOADS)),
       "confirmation":((40,80),tuple(range(340101,340125)),"equal",tuple(LOADS)),
       "capacity_sensitivity":((80,),tuple(range(350101,350109)),"proportional",("high","surge"))}
MOVE_TARGET,FIRST_TARGET,WAIT_LIMIT,MATCH_MARGIN,MOVE_MARGIN,WAIT_RETAIN=.05,.005,.10,-.005,1.05,.01
MODEL=None


def source_hashes():
    files=("prepare_placement_cohort.py","first_placement_solver.py","placement_forecast.py","first_placement_policy.py",
           "analyze_first_placement.py","run_first_placement.py")
    return {**prior.source_hashes(),**{n:first.sha(Path(__file__).with_name(n)) for n in files}}


def freeze():
    d,bundle,_=prior.freeze();c=prior.gate();require(c["chosen"]==LATEST,"Latest model differs")
    archived=prior.OUT/"confirmation.json";audit=first.load(prior.OUT/"confirmation_validation.json")
    require(audit["status"]=="passed" and audit["result_sha256"]==first.sha(archived),"Prior confirmation not authenticated")
    cohort=first.load(OUT/"cohort_audit.json")
    interrupted=OUT/"interrupted";old_protocol=first.load(interrupted/"original_protocol.json")
    old_sources=old_protocol["source_sha256"];new_sources=source_hashes()
    changed=("first_placement_solver.py","first_placement_policy.py","run_first_placement.py")
    require(all(first.sha(interrupted/n)==old_sources[n] for n in changed),"Interrupted source snapshot differs")
    require(all(new_sources[n]==v for n,v in old_sources.items() if n not in changed),"Unrelated frozen source changed")
    checkpoint=interrupted/"development_checkpoint.jsonl"
    plan=dict(previous_protocol_sha256=first.sha(prior.OUT/"protocol.json"),previous_selection_sha256=first.sha(prior.OUT/"selection.json"),
              previous_result_sha256=audit["result_sha256"],previous_validation_sha256=first.sha(prior.OUT/"confirmation_validation.json"),
              previous_clarification_sha256=first.sha(prior.OUT/"protocol_clarification.json"),
              development_cohort_sha256=first.sha(DEV),sealed_test_sha256=cohort["files"][TEST.stem]["sha256"],
              cohort_audit_sha256=first.sha(OUT/"cohort_audit.json"),source_sha256=new_sources,design=d,
              interrupted_protocol_sha256=first.sha(interrupted/"original_protocol.json"),
              interrupted_checkpoint_sha256=first.sha(checkpoint), interrupted_completed_scenarios=68,
              recovery="Original development stopped after 68 complete scenarios when a placement CP-SAT stage returned UNKNOWN and generic simulation fallback advanced without the research audit. Original sources and checkpoint archived. Only when initial solve is UNKNOWN/FEASIBLE retry equivalent exact lex stages within a bounded budget; if still uncertified return reference unchanged, UNRESOLVED, no alternate used. Original success path unchanged. Reuse 68 authenticated complete exact original records, adding derived recovery-count fields. Uncertified forecast continuation rejects candidate and keeps reference. Audit all records before selection; no test data accessed during recovery.",
              prediction_selection_sha256=first.sha(prior.balance.equity.churn.los.PREDICTION),
              rules={n:asdict(c) for n,c in RULES.items()},controls=list(CONTROLS),
              stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
              margins=first.MARGINS,move_target=MOVE_TARGET,first_target=FIRST_TARGET,ordinary_wait_limit=WAIT_LIMIT,
              match_margin=MATCH_MARGIN,move_margin=MOVE_MARGIN,wait_retain=WAIT_RETAIN,
              method="Reconstruct latest proactive action on realized state. Consider when newcomer exists and first mismatch or alternative ordinary admissions possible, nonterminal. Fixed mode retains incumbent assignments and roster; near retains incumbent destinations and allows ordinary exchanges; joint only already moved incumbent identities can change destination or stay. Severe roster, ordinary score at least latest's, waiting cost <= clinical anchor price +300, cutoff and aged safeguards, matched incumbents and anchor-matched protected identities. No increase R,D or four group moves; all four group match and first-match totals nondecreasing. Ward-demand forecast 1,3,6 clipped periods; future arrivals count from prior posterior, Dirichlet 30 training-equivalent observations and visible past arrivals by ward and initial group; empirical donor survival for future arrivals, clinical conditional survival assigned patients, discounted potential occupancy of excluded pending based on expected anchor releases and high demand priority. Convex hinge shortage weighted positive excess plus hinges above 1,2,4 beds; high excess weight 3. Assignment/selection-dependent shortage. First objective lex(max high new matches,max total new matches,min shortage,R,D,H,price,-score); forecast objective shortage first. Strict improvement vs latest anchor. Joint confirm requires 4+6 paired four-period prediction worlds, original queue/admission/move/high wait safeguards plus ordinary waiting, four group moves/rates, newcomer moves and high/all first-match guards, projected improvement in each forecast sample. No actual future events in decisions. Posthoc calibration records adaptive/static expected arrivals and clinical/score-only releases of currently assigned cohort.",
              development="Eleventh prior confirmation becomes development; 12 prior clusters, 96 identical scenarios. Six controls reused by exact hash and first metrics recomputed; five candidate trajectories freshly run. Overall/heavy/surge point safeguards vs latest including four group match/move, ordinary mean and weighted waiting +.10h, ordinary P90 +1h, subgroup new transfer ratios <=1.05, first match >=-.5pp. Primary surge new transfer rate per 100 newcomer occupied days reduction >=5% vs latest; moves per admission and proportion moved nonincrease; high first match gain >=.5pp; wait retained >=1% vs earlier fixed; both half-seed newcomer reductions nonnegative. Prefer qualified, directional safe, then safe, otherwise exploratory by least failed safeguard and primary counts, normalized practical shortfall and new move reduction, name. No post-test tuning.",
              confirmation="192 fresh paired twelfth cases plus 16 proportional capacity with separate seeds. Primary surge newcomer transfers/100 newcomer occupied days superiority and >=5% point decrease vs latest; per 100 admissions and moved patient fraction nonincrease plus NI; high first matching superiority and >=.5pp gain, ordinary waiting and high overall matching NI, waiting retained >=1% superiority vs earlier fixed. All point guards converted to one-sided 95% interval guards in three scopes vs latest. Six controls reported. Scene-equal paired seed-cluster 50,000 bootstrap. Forecast observed errors derived only after actual trajectory. Report each failed gate.")
    path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==json.loads(json.dumps(plan)),"Frozen placement protocol changed")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    v,c=first.load(OUT/"development_validation.json"),first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==first.sha(OUT/"development.json")
            and v["protocol_sha256"]==first.sha(OUT/"protocol.json") and v["selection_recomputed"]==c
            and v["selection_sha256"]==first.sha(OUT/"selection.json"),"Development selection not verified")
    return c


def methods_for(stage):return (*CONTROLS,*RULES) if stage=="development" else (*CONTROLS,gate()["chosen"])


def records_for(profiles,d,stage,bundle):
    data=[dict(zone=p["zone"],scores=[p["scores"][0]],features=p["features"]) for p in profiles]
    knots,clinical=bundle.predict_curves(data,mode="clinical");sk,score=bundle.predict_curves(data,mode="score")
    require(np.array_equal(knots,sk) and knots[0]==0 and np.all(np.diff(knots)>0),"Invalid CDF grid")
    for v in (clinical,score):require(v.shape==(len(profiles),len(knots)) and np.all(np.isfinite(v)) and np.all(v[:,0]==0) and np.all(v[:,-1]==1) and np.all(np.diff(v,axis=1)>=-1e-12),"Invalid CDF")
    pred={p["profile_id"]:(a.tolist(),b.tolist()) for p,a,b in zip(profiles,np.round(clinical,10),np.round(score,10))}
    require(len(pred)==len(profiles),"Repeated cases")
    beds,seeds,layout,levels=SPECS[stage];items=[]
    for b in beds:
        for level in levels:
            for seed in seeds:
                s=make_scenario(profiles,d,seed=seed,beds=b,layout=layout,level=level);s["los_knots"]=knots.tolist()
                for p in s["patients"].values():p["clinical_cdf"],p["score_cdf"]=pred[p["profile_id"]]
                items.append(dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return items


def archive(items):
    old=first.load(prior.OUT/"confirmation.json");want={x["id"]:x["sha256"] for x in items}
    require(all(old["manifest"]["scenarios"].get(k)==v for k,v in want.items()),"Archived scene differs")
    refs={(r["scenario"],r["method"]):r for r in old["runs"] if r["scenario"] in want and r["method"] in CONTROLS}
    require(len(refs)==len(items)*len(CONTROLS),"Incomplete archived controls")
    return refs


def init_worker():
    global MODEL
    prior.init_worker();MODEL=prior.MODEL


def run_trajectory(n,s,d):
    if n in CONTROLS:
        r=prior.run_trajectory(n,s,d)
        return dict(r,placement_metrics=first_placement_metrics(s,r["trace"]))
    cfg=RULES[n];wait=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    policy=PlacementPolicy(cfg,pressure_for(s,d),d,MODEL,wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0
    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        try:a=policy.decide(rows,zones,prev,M,admitted,t,arrivals)
        except RuntimeError as exc:raise AssertionError(f"Unresolved trajectory {n}, decision {t}: {exc}") from exc
        f=check_assignment(rows,zones,prev,M,a)
        guard,stats=dict(policy.last_audit),dict(policy.last_stats);loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*guard["raw_loss_score"],"Priority audit differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        audits.append(dict(guard=guard,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a
    r=simulate(s,decide,s["move_budget"],HIGH);require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Placement solver failure")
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
                        forecast_rejections=sum(h["forecast_rejected"] for h in hs))
    r["group_metrics"]=group_metrics(s,r["trace"]);r["placement_metrics"]=first_placement_metrics(s,r["trace"])
    r["forecast_errors"]=forecast_errors(s,r["trace"])
    add_recovery_counts(r)
    return r


def one_job(payload):
    rec,names,d=payload;return rec["id"],[dict(scenario=rec["id"],**run_trajectory(n,rec["scenario"],d)) for n in names]


def add_recovery_counts(run):
    histories=[s["guard"]["placement"] for s in run["trace"]]
    solutions=[h["alternate"] for h in histories if h["alternate"] is not None]
    run["metrics"].update(placement_unresolved=sum(x["status"]=="UNRESOLVED" for x in solutions),
                          placement_recovered=sum(x["status"]=="OPTIMAL" and "recovery" in x for x in solutions),
                          forecast_unresolved=sum("forecast_unresolved" in h for h in histories))


def restore_interrupted(plan,manifest):
    path=OUT/"interrupted"/"development_checkpoint.jsonl"
    old=first.load(OUT/"interrupted"/"original_protocol.json")
    require(first.sha(path)==plan["interrupted_checkpoint_sha256"],"Interrupted checkpoint hash differs")
    done={}
    with path.open(encoding="utf-8") as stream:
        h=json.loads(next(stream));require(h["protocol_sha256"]==plan["interrupted_protocol_sha256"] and h["source_sha256"]==old["source_sha256"]
                    and h["scenarios"]==manifest["scenarios"] and h["methods"]==manifest["methods"] and h["archived_controls"]==manifest["archived_controls"],"Interrupted manifest differs")
        for line in stream:
            if not line.strip():continue
            rec=json.loads(line);sid=rec["id"];require(sid not in done and sid in manifest["scenarios"] and {r["method"] for r in rec["runs"]}==set(RULES),"Interrupted scenario invalid")
            for r in rec["runs"]:
                require(r["scenario"]==sid and len(r["trace"])==60 and r["metrics"]["fallback_count"]==0,"Interrupted trace invalid")
                add_recovery_counts(r);require(r["metrics"]["placement_unresolved"]==r["metrics"]["placement_recovered"]==r["metrics"]["forecast_unresolved"]==0,"Interrupted result was not certified")
            done[sid]=rec["runs"]
    require(len(done)==plan["interrupted_completed_scenarios"],"Interrupted trace count differs")
    return done


def run_stage(d,bundle,stage,workers,plan):
    names=methods_for(stage);dev=stage=="development"
    if not dev:require(first.sha(TEST)==plan["sealed_test_sha256"],"Twelfth seal differs")
    items=records_for(first.load(DEV if dev else TEST)["profiles"],d,stage,bundle)
    refs=archive(items) if dev else {};compute=tuple(RULES) if dev else names
    manifest=dict(protocol_sha256=first.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else first.sha(OUT/"selection.json"),methods=list(names),
                  scenarios={r["id"]:r["sha256"] for r in items},archived_controls=plan["previous_result_sha256"] if dev else None,
                  interrupted_checkpoint_sha256=plan["interrupted_checkpoint_sha256"] if dev else None)
    target=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if target.exists():require(first.load(target)["manifest"]==manifest,"Existing placement output differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Placement checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:
        if dev:done=restore_interrupted(plan,manifest)
        with checkpoint.open("w",encoding="utf-8") as stream:
            stream.write(json.dumps(manifest)+"\n")
            for sid,runs in done.items():stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as pool:
        for f in as_completed([pool.submit(one_job,(rec,compute,d)) for rec in items if rec["id"] not in done]):
            sid,runs=f.result();done[sid]=runs;stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[]
    for rec in items:
        sid=rec["id"];lookup={r["method"]:r for r in done[sid]}
        for n in names:
            if dev and n in CONTROLS:
                r=refs[sid,n];runs.append(dict(r,placement_metrics=first_placement_metrics(rec["scenario"],r["trace"])))
            else:runs.append(lookup[n])
    first.old.compact_save(target,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,summary=first.summary(runs),
                                       group_summary=group_summary(runs),placement_summary=placement_summary(runs),manifest=manifest))
    try:checkpoint.unlink()
    except PermissionError:pass


def scopes(result,scenarios):return prior.scopes(result,scenarios)


def point_checks(t,g,p,name,ref):
    a,b=t[name],t[ref];u,v=g[name],g[ref];x,y=p[name],p[ref]
    return {**first.point_safeguards(a,b),
            **{k:x[k]-y[k]<=WAIT_LIMIT for k in ("ordinary_mean_wait_h","ordinary_weighted_wait_h")},
            "ordinary_p90":x["ordinary_p90_wait_h"]-y["ordinary_p90_wait_h"]<=1,
            **{k:x[k]>=y[k]+MATCH_MARGIN for k in ("all_new_first_match_rate","high_new_first_match_rate","lower_new_first_match_rate")},
            **{g+"_match":u[g+"_matching_rate"]>=v[g+"_matching_rate"]+MATCH_MARGIN for g in GROUPS},
            **{g+"_move":u[g+"_move_rate"]<=MOVE_MARGIN*v[g+"_move_rate"] for g in GROUPS},
            **{k:x[k]<=MOVE_MARGIN*y[k] for k in tuple(g+"_moves_per_100_patient_days" for g in ("all_new","high_new","lower_new","protected_new","ordinary_new"))}}


def select(result,scenarios):
    parts=scopes(result,scenarios);tables={k:first.summary(v[0]) for k,v in parts.items()};group_tables={k:group_summary(v[0]) for k,v in parts.items()}
    placement_tables={k:placement_summary(v[0]) for k,v in parts.items()};s,ss=parts["surge"];seeds=sorted({x["seed"] for x in ss.values()})
    halves=[placement_summary(first.subset(s,ss,lambda z:z["seed"] in p)[0]) for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    t,g,p=tables["surge"],group_tables["surge"],placement_tables["surge"];candidates={}
    mv="all_new_moves_per_100_patient_days";fm="high_new_first_match_rate";w="weighted_wait_h_per_applicant"
    for n in RULES:
        checks={k:point_checks(tables[k],group_tables[k],placement_tables[k],n,LATEST) for k in tables}
        fails=sum(not v for c in checks.values() for v in c.values());drop=1-p[n][mv]/p[LATEST][mv];gain=p[n][fm]-p[LATEST][fm]
        wait=1-t[n][w]/t[PRIOR][w];half=[1-h[n][mv]/h[LATEST][mv] for h in halves]
        primary=dict(new_moves=drop>=MOVE_TARGET,moves_admissions=p[n]["all_new_moves_per_100_admissions"]<=p[LATEST]["all_new_moves_per_100_admissions"],
                     moved_patient=p[n]["all_new_moved_patient_rate"]<=p[LATEST]["all_new_moved_patient_rate"],first_high=gain>=FIRST_TARGET,
                     wait_retain=wait>=WAIT_RETAIN,halves=min(half)>=0)
        shortfall=max(0,(MOVE_TARGET-drop)/MOVE_TARGET)+max(0,(FIRST_TARGET-gain)/FIRST_TARGET)+max(0,(WAIT_RETAIN-wait)/WAIT_RETAIN)
        candidates[n]=dict(safe=fails==0,checks=checks,failed_safeguards=fails,primary=primary,
                           failed_primary=sum(not v for v in primary.values()),new_move_reduction=drop,high_first_gain=gain,
                           retained_wait=wait,half_new_moves=half,practical_shortfall=shortfall,
                           qualified=fails==0 and all(primary.values()),directional=fails==0 and drop>0 and gain>=0 and wait>=WAIT_RETAIN)
    chosen=max(RULES,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],candidates[n]["safe"],
                                  -(candidates[n]["failed_primary"]+candidates[n]["failed_safeguards"]),
                                  -candidates[n]["practical_shortfall"],candidates[n]["new_move_reduction"],n))
    return dict(chosen=chosen,qualified=candidates[chosen]["qualified"],candidates=candidates,tables=tables,
                group_tables=group_tables,placement_tables=placement_tables)


def analyze(result,scenarios,chosen):
    stats={};guards={}
    for label,(runs,ss) in scopes(result,scenarios).items():
        comparisons={n:first.analyze_pair(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        groups={n:paired_groups(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        placements={n:paired_placement(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        candidate=[r["forecast_errors"] for r in runs if r["method"]==chosen]
        errors={k:mean(x[k] for x in candidate) for k in candidate[0]}
        stats[label]=dict(summary=first.summary(runs),group_summary=group_summary(runs),placement_summary=placement_summary(runs),
                          comparisons=comparisons,group_comparisons=groups,placement_comparisons=placements,forecast_errors=errors)
        p,g=placements[LATEST],groups[LATEST]
        guards[label]={**first.interval_safeguards(comparisons[LATEST]),
            **{k:p[k]["upper_95"]<=WAIT_LIMIT for k in ("ordinary_mean_wait_h","ordinary_weighted_wait_h")},
            "ordinary_p90":p["ordinary_p90_wait_h"]["upper_95"]<=1,
            **{k:p[k]["lower_95"]>=MATCH_MARGIN for k in ("all_new_first_match_rate","high_new_first_match_rate","lower_new_first_match_rate")},
            **{x+"_match":g[x+"_matching_rate"]["lower_95"]>=MATCH_MARGIN for x in GROUPS},
            **{x+"_move":g[x+"_move_rate"]["ratio_upper_95"]<=MOVE_MARGIN for x in GROUPS},
            **{k:p[k]["ratio_upper_95"]<=MOVE_MARGIN for k in tuple(x+"_moves_per_100_patient_days" for x in ("all_new","high_new","lower_new","protected_new","ordinary_new"))}}
    s=stats["surge"];p=s["placement_comparisons"][LATEST];mv=p["all_new_moves_per_100_patient_days"];fm=p["high_new_first_match_rate"]
    w=s["comparisons"][PRIOR]["weighted_wait_h_per_applicant"]
    adm=p["all_new_moves_per_100_admissions"];moved=p["all_new_moved_patient_rate"]
    acceptance=dict(new_move_superiority=mv["upper_95"]<0,new_move_practical=-mv["difference"]>=MOVE_TARGET*mv["reference_mean"],
                    moves_per_admission=adm["difference"]<=0 and adm["ratio_upper_95"]<=MOVE_MARGIN,
                    moved_patient=moved["difference"]<=0 and moved["upper_95"]<=.005,
                    high_first_superiority=fm["lower_95"]>0,high_first_practical=fm["difference"]>=FIRST_TARGET,
                    wait_retain=w["upper_95"]<0 and -w["difference"]>=WAIT_RETAIN*w["reference_mean"],quality=guards)
    return dict(chosen=chosen,scopes=stats,acceptance=acceptance,seed_clusters=len({z["seed"] for z in scenarios.values()}),bootstrap_draws=50000)


def main():
    p=ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);a=p.parse_args()
    d,bundle,plan=freeze()
    if a.stage=="select":
        from verify_first_placement import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan);c=select(r,s);require(v["selection_recomputed"]==c,"Independent selection differs")
        first.save(OUT/"selection.json",c);v["selection_sha256"]=first.sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Chosen",c["chosen"],"qualified",c["qualified"],flush=True)
        for n,v in c["candidates"].items():print(n,{k:w for k,w in v.items() if k!="checks"},flush=True)
    elif a.stage=="verify":
        from verify_first_placement import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan);stat=analyze(r,s,c)
            first.save(OUT/f"{stage}_validation.json",v);first.save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,bundle,a.stage,a.workers,plan)


if __name__=="__main__":main()
