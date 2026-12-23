"""Frozen development, independent confirmation and ablations for transfer risk."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from hashlib import file_digest
import json
import mmap
from pathlib import Path
import re
from time import perf_counter

import numpy as np

import run_first_placement as base
import run_first_placement_extension as extension
import prepare_transfer_risk_cohort as cohort
from analyze_equity_groups import GROUPS, group_metrics, group_summary, paired_groups
from analyze_first_placement import first_placement_metrics, placement_summary, paired_placement
from clinical_los_policy import visible_los
from evaluation import check_assignment, scenario_digest, score_at, simulate, state_rows
from multistage_policy import visible_features
from run_stability_benchmark import HIGH, LOADS, pressure_for, make_scenario
from stability_model import priority_cutoff
from transfer_risk_forecast import TransferRiskPredictor, prediction_record, evaluate_predictions
from transfer_risk_policy import RULES, TransferRiskPolicy
from verify_experiment import require

first=base.first
OUT=cohort.OUTPUT
DEV=base.TEST
TEST=OUT/"sealed_test_profiles.json"
LATEST=base.LATEST
PRIOR=base.PRIOR
PREVIOUS="near600_shortage_confirm"
CONTROLS=(LATEST, PRIOR, PREVIOUS)
PREDICTIVE=tuple(n for n,c in RULES.items() if c.use_risk)
SPECS={"development":((40,80),tuple(range(340101,340113)),"equal",tuple(LOADS)),
       "confirmation":((40,80),tuple(range(360101,360125)),"equal",tuple(LOADS)),
       "capacity_sensitivity":((80,),tuple(range(370101,370109)),"proportional",("high","surge"))}
MOVE_TARGET=.05
MATCH_MARGIN=-.005
WAIT_LIMIT=.10
MOVE_MARGIN=1.05
WAIT_RETAIN=.01
MODEL=PREDICTOR=None


def sha(path):
    with path.open("rb") as f:return file_digest(f,"sha256").hexdigest()


def source_hashes():
    names=("prepare_transfer_risk_cohort.py","transfer_risk_forecast.py","train_transfer_risk.py",
           "transfer_risk_solver.py","transfer_risk_solver_test.py","transfer_risk_policy.py","run_transfer_risk.py","verify_transfer_risk.py")
    return {**extension.source_hashes(),**{n:sha(Path(__file__).with_name(n)) for n in names}}


def freeze():
    d,bundle,_=base.freeze()
    v=first.load(extension.OUT/"confirmation_validation.json");old=extension.OUT/"confirmation.json"
    require(v["status"]=="passed" and v["result_sha256"]==sha(old),"Unauthenticated twelfth reference")
    require(extension.gate()["chosen"]==PREVIOUS,"Prior experimental control differs")
    a=first.load(OUT/"cohort_audit.json")
    require(a["candidate_rank_start"]==35501 and a["candidate_rank_end"]==38500,"Incorrect new cohort")
    plan=dict(previous_protocol_sha256=sha(extension.OUT/"protocol.json"),previous_result_sha256=sha(old),
              previous_validation_sha256=sha(extension.OUT/"confirmation_validation.json"),previous_selection_sha256=sha(extension.OUT/"selection.json"),
              development_cohort_sha256=sha(DEV),sealed_test_sha256=a["files"][TEST.stem]["sha256"],cohort_audit_sha256=sha(OUT/"cohort_audit.json"),
              prediction_model_sha256=sha(OUT/"prediction_model.json"),prediction_fit_sha256=sha(OUT/"prediction_diagnostic.json"),
              source_sha256=source_hashes(),design=d,controls=list(CONTROLS),
              stages={n:dict(beds=list(b),seeds=list(s),layout=l,loads=list(v)) for n,(b,s,l,v) in SPECS.items()},
              rules={n:asdict(c) for n,c in RULES.items()},margins=first.MARGINS,move_target=MOVE_TARGET,
              match_margin=MATCH_MARGIN,ordinary_wait_limit=WAIT_LIMIT,move_margin=MOVE_MARGIN,wait_retain=WAIT_RETAIN,
              method="Fixed full proactive admission roster. All anchor nonmoving incumbents retained; only previously mismatched anchor movers may stay on original bed, maximum three deferral decisions per person. A return to preference requires extra same-ward first matches in the same exclusive severity class at equal or higher score. A wrong-to-wrong move may stay if groups and first-match totals preserved. Optional ordinary credit within 25bp accrued ordinary occupancy, at most one per decision, short-stay unpaired return or ordinary first-match loss (at most 1% accrued ordinary admissions and displaced newcomer six-step discharge >=.5, risk<=.5); original locked and cumulative global mismatch limit, permit one additional current mismatch relative to prior per-step allowance, require one saved actual transfer per credit. CP-SAT minimizes expected future transfers plus immediate moves and .15 per credit, then R,D, high and all first match, convex projected shortage and credit. Swap-only excludes direct risk; risk-old uses old adaptive demand. Exact optimal or unchanged reference on timeout. Predictors frozen on historical cohort 11, diagnosed on 12.",
              development="96 paired archived twelfth scenes, first 12 seeds. Three controls reused; four candidates newly run. Point safety all/heavy/surge. Target surge total transfer reduction >=5%, newcomer/high/ordinary move rates nonincrease, both half-seed reductions nonnegative, prior weighted waiting gain>=1%. Select among predictive arms by qualification, directional safe, safety, fewest failed gates then largest reduction. Swap-only is a diagnostic ablation. No new clinical data access before selection.",
              confirmation="192 new paired scenes plus 16 proportional capacity, all fixed arms and three controls. Selected vs latest surge one-sided 95% seed-cluster bootstrap for move superiority, >=5% point reduction, high/ordinary/new move point nonincrease, all scope quality incl four group matching >=-.5pp, ordinary mean/weighted waiting <=+.10h, P90<=+1h, move ratio<=1.05. Retain prior weighted waiting gain>=1%, upper<0. 50k bootstrap. No post-test tuning.")
    plan=json.loads(json.dumps(plan));path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==plan,"Frozen transfer risk protocol differs")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    v,c=first.load(OUT/"development_validation.json"),first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==sha(OUT/"development.json")
            and v["protocol_sha256"]==sha(OUT/"protocol.json") and v["selection_sha256"]==sha(OUT/"selection.json")
            and v["selection_recomputed"]==c,"Development selection not independently verified")
    return c


def records_for(profiles,d,stage,bundle):
    visible=[dict(zone=p["zone"],scores=[p["scores"][0]],features=p["features"]) for p in profiles]
    knots,clinical=bundle.predict_curves(visible,mode="clinical");sk,score=bundle.predict_curves(visible,mode="score")
    require(np.array_equal(knots,sk) and knots[0]==0 and np.all(np.diff(knots)>0),"Invalid CDF grid")
    for v in (clinical,score):
        require(v.shape==(len(profiles),len(knots)) and np.all(np.isfinite(v)) and np.all(v[:,0]==0)
                and np.all(v[:,-1]==1) and np.all(np.diff(v,axis=1)>=-1e-12),"Invalid clinical CDF")
    pred={p["profile_id"]:(a.tolist(),b.tolist()) for p,a,b in zip(profiles,np.round(clinical,10),np.round(score,10))}
    beds,seeds,layout,levels=SPECS[stage];items=[]
    for b in beds:
        for level in levels:
            for seed in seeds:
                s=make_scenario(profiles,d,seed=seed,beds=b,layout=layout,level=level);s["los_knots"]=knots.tolist()
                for p in s["patients"].values():p["clinical_cdf"],p["score_cdf"]=pred[p["profile_id"]]
                items.append(dict(id=f"{layout}-{b}-{level}-{seed}",sha256=scenario_digest(s),scenario=s))
    return items


def compact_control(run):
    for step in run["trace"]:
        g=step.get("guard") or {};step["guard"]={k:g[k] for k in ("waiting_cost","ref_waiting_cost") if k in g}
        stats=step.get("solver_stats") or {}
        step["solver_stats"]={k:stats[k] for k in ("changed","budget_changed","forecast_evaluated","fallback","optimal","feasible") if k in stats}
    return run


def development_archive(items):
    path=extension.OUT/"confirmation.json";want={r["id"]:r["sha256"] for r in items};result={}
    with path.open("rb") as f,mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as mm:
        boundary=mm.find(b'],"runs":[');end=mm.rfind(b'],"summary":',boundary)
        require(boundary>=0 and end>=0,"Unknown archive layout")
        refs={m[1].decode():m[2].decode() for m in re.compile(br'\{"id":"(equal-[-a-z0-9]+)","sha256":"([0-9a-f]+)"').finditer(mm,0,boundary)}
        require(all(refs.get(sid)==h for sid,h in want.items()),"Development scenario differs from archive")
        recs=list(re.compile(br'\{"scenario":"(equal-[-a-z0-9]+)","method":"([^"]+)"').finditer(mm,boundary,end))
        for i,m in enumerate(recs):
            sid,n=m[1].decode(),m[2].decode()
            if sid in want and n in CONTROLS:
                run=json.loads(mm[m.start():recs[i+1].start()-1 if i+1<len(recs) else end])
                require(run["method"]==n and run["scenario"]==sid,"Invalid archived run")
                result[sid,n]=compact_control(run)
    require(len(result)==len(items)*len(CONTROLS),"Missing archived development controls")
    return result


def init_worker():
    global MODEL,PREDICTOR
    extension.init_worker();MODEL=extension.MODEL;PREDICTOR=TransferRiskPredictor(MODEL)


def reference_predictions(s,run,d):
    prev=dict(s["initial"]);admitted={p:0 for p in prev};moves=Counter();observed=Counter();arrivals=[]
    for step in run["trace"]:
        t=step["t"];a=step["assignment"];prev={p:b for p,b in prev.items() if p not in step["departures"]}
        rows=state_rows(s,t,prev,admitted);visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows));PREDICTOR.history_update(observed,rows,prev,t)
        q=PREDICTOR.project(rows,s["zones"],prev,a,admitted,t,arrivals,observed,s["los_knots"],moves,actual_only=True)
        step["guard"]["transfer"]={"forecast_evaluation":prediction_record(q,s["zones"],a)}
        moves.update(p for p,b in prev.items() if a[p]!=b);admitted.update({p:t for p in set(a)-set(prev)});prev=dict(a)
    run["prediction_totals"]=evaluate_predictions(s,run["trace"])


def run_trajectory(n,s,d):
    if n in CONTROLS:
        r=compact_control(extension.run_trajectory(n,s,d))
        if n==LATEST:reference_predictions(s,r,d)
        return r
    wait=first.old.WAIT_FORECAST or first.load(first.old.DEV.parent/"protocol.json")["forecast"]
    cfg=RULES[n];policy=TransferRiskPolicy(cfg,PREDICTOR,pressure_for(s,d),d,MODEL,wait,s["seed"],s["los_knots"])
    admitted={p:0 for p in s["initial"]};arrivals=[];audits=[];moved=Counter();high_moves=0
    def decide(rows,zones,prev,M):
        nonlocal high_moves
        t=len(audits);start=perf_counter();visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        a=policy.decide(rows,zones,prev,M,admitted,t,arrivals);f=check_assignment(rows,zones,prev,M,a)
        g,stats=dict(policy.last_audit),dict(policy.last_stats);loss=priority_cutoff(rows,zones,prev)[3]-f[1]
        require(loss==100*g["raw_loss_score"],"Priority audit differs")
        changes=[p for p,b in prev.items() if a[p]!=b];moved.update(changes);high_moves+=sum(score_at(s["patients"][p],t)>=HIGH for p in changes)
        admitted.update({p:t for p in set(a)-set(prev)})
        keep=("waiting_cost","ref_waiting_cost","minimum_mismatch","locked_mismatch","allowance","cumulative_limit",
              "cumulative_occupied","cumulative_regret","regret","raw_loss_score","total_score_loss","cumulative_loss_limit","transfer")
        g={k:g[k] for k in keep if k in g};audits.append(dict(guard=g,solver_stats=stats,priority_loss=loss,solver_seconds=perf_counter()-start))
        return a
    r=simulate(s,decide,s["move_budget"],HIGH)
    require(len(audits)==s["horizon"] and r["metrics"]["fallback_count"]==0,"Transfer risk trajectory unresolved")
    for step,a in zip(r["trace"],audits):step.update(a)
    r["metrics"].update(repeat_moves=sum(max(0,c-1) for c in moved.values()),high_score_moves=high_moves,priority_loss_steps=sum(a["priority_loss"]>0 for a in audits))
    r=first.old.enrich(s,dict(method=n,**r));r["group_metrics"]=group_metrics(s,r["trace"]);r["placement_metrics"]=first_placement_metrics(s,r["trace"])
    r["prediction_totals"]=evaluate_predictions(s,r["trace"])
    history=[a["guard"]["transfer"] for a in audits];alt=[h["alternate"] for h in history if h["alternate"] is not None]
    r["mechanism"]=dict(changed=sum(h["accepted"] for h in history),solves=len(alt),unresolved=sum(a["status"]=="UNRESOLVED" for a in alt),
                        deferred=sum(len(a["deferred"]) for a in alt),credit=history[-1]["credit_spent"],first_credit=history[-1]["first_credit_spent"],
                        immediate_moves_saved=sum(a["reference"]["R"]-a["result"]["R"] for a in alt),
                        forecast_risk_saved=sum(a["reference"]["risk"]-a["result"]["risk"] for a in alt)/10000,
                        first_high_gain=sum(a["result"]["high_first_matches"]-a["reference"]["high_first_matches"] for a in alt),
                        first_gain=sum(a["result"]["first_matches"]-a["reference"]["first_matches"] for a in alt))
    return r


def one_job(payload):
    rec,names,d,archived=payload;s=rec["scenario"];out=[]
    for n in names:
        if n in archived:
            run=archived[n]
            if n==LATEST:reference_predictions(s,run,d)
        else:run=run_trajectory(n,s,d)
        out.append(dict(run,scenario=rec["id"]))
    return rec["id"],out


def run_stage(d,bundle,stage,workers,plan):
    dev=stage=="development"
    if dev:profiles=first.load(DEV)["profiles"]
    else:
        gate();audit,h,payload=cohort.verify_sealed()
        require(h==plan["cohort_audit_sha256"] and sha(TEST)==plan["sealed_test_sha256"],"New cohort seal differs")
        profiles=payload["profiles"]
    items=records_for(profiles,d,stage,bundle);names=(*CONTROLS,*RULES)
    manifest=dict(protocol_sha256=sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else sha(OUT/"selection.json"),methods=list(names),
                  scenarios={r["id"]:r["sha256"] for r in items},archived=plan["previous_result_sha256"] if dev else None)
    path=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if path.exists():require(first.load(path)["manifest"]==manifest,"Existing transfer risk stage differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Transfer risk checkpoint differs")
            for line in stream:
                if line.strip():
                    x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    archived=development_archive(items) if dev else {};start=perf_counter()
    pending=[(r,names,d,{n:archived[r["id"],n] for n in CONTROLS} if dev else {}) for r in items if r["id"] not in done]
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=init_worker) as pool:
        for future in as_completed([pool.submit(one_job,job) for job in pending]):
            sid,runs=future.result();done[sid]=runs
            stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    runs=[r for rec in items for r in done[rec["id"]]]
    first.old.compact_save(path,dict(stage=stage,methods=list(names),scenarios=items,runs=runs,manifest=manifest))
    checkpoint.unlink()


def tables(runs):
    return dict(summary=first.summary(runs),group_summary=group_summary(runs),placement_summary=placement_summary(runs))


def checks(t,n,ref):
    a,b=t["summary"][n],t["summary"][ref];g,h=t["group_summary"][n],t["group_summary"][ref];x,y=t["placement_summary"][n],t["placement_summary"][ref]
    return dict(**first.point_safeguards(a,b),
                **{k:x[k]-y[k]<=WAIT_LIMIT for k in ("ordinary_mean_wait_h","ordinary_weighted_wait_h")},
                ordinary_p90=x["ordinary_p90_wait_h"]-y["ordinary_p90_wait_h"]<=1.,
                **{k:g[k]>=h[k]+MATCH_MARGIN for k in (p+"_matching_rate" for p in GROUPS)},
                **{k:g[k]<=MOVE_MARGIN*h[k] for k in (p+"_move_rate" for p in GROUPS)},
                **{k:x[k]>=y[k]+MATCH_MARGIN for k in ("high_new_first_match_rate","all_new_first_match_rate","lower_new_first_match_rate")},
                **{k:x[k]<=MOVE_MARGIN*y[k] for k in ("all_new_moves_per_100_patient_days","high_new_moves_per_100_patient_days","lower_new_moves_per_100_patient_days")})


def select(result,scenarios):
    parts=base.scopes(result,scenarios);tt={k:tables(v[0]) for k,v in parts.items()}
    runs,ss=parts["surge"];seeds=sorted({s["seed"] for s in ss.values()});t=tt["surge"]
    halves=[tables(first.subset(runs,ss,lambda z:z["seed"] in p)[0])["summary"]
            for p in (set(seeds[:len(seeds)//2]),set(seeds[len(seeds)//2:]))]
    a,g,p=t["summary"],t["group_summary"],t["placement_summary"];mv="moves_per_100_patient_days";w="weighted_wait_h_per_applicant";c={}
    for n in RULES:
        quality={k:checks(v,n,LATEST) for k,v in tt.items()};safe=all(all(v.values()) for v in quality.values())
        drop=1-a[n][mv]/a[LATEST][mv];retain=1-a[n][w]/a[PRIOR][w];half=[1-v[n][mv]/v[LATEST][mv] for v in halves]
        primary=dict(moves=drop>=MOVE_TARGET,retained_wait=retain>=WAIT_RETAIN,halves=min(half)>=0,
                     newcomer=p[n]["all_new_moves_per_100_patient_days"]<=p[LATEST]["all_new_moves_per_100_patient_days"],
                     high=g[n]["current_high_move_rate"]<=g[LATEST]["current_high_move_rate"],ordinary=g[n]["unprotected_move_rate"]<=g[LATEST]["unprotected_move_rate"])
        failed=sum(not q for v in quality.values() for q in v.values())
        c[n]=dict(safe=safe,quality=quality,primary=primary,failed=failed,failed_primary=sum(not v for v in primary.values()),
                  reduction=drop,retained_wait=retain,halves=half,qualified=safe and all(primary.values()),
                  directional=safe and drop>0 and retain>=WAIT_RETAIN and all(primary[x] for x in ("newcomer","high","ordinary")))
    chosen=max(PREDICTIVE,key=lambda n:(c[n]["qualified"],c[n]["directional"],c[n]["safe"],-(c[n]["failed"]+c[n]["failed_primary"]),c[n]["reduction"],n))
    return dict(chosen=chosen,qualified=c[chosen]["qualified"],candidates=c,tables=tt)


def sum_values(rows):
    x=Counter()
    for r in rows:x.update(r)
    return x


def prediction_summary(runs):
    by_name={}
    for r in runs:
        if "prediction_totals" in r:by_name.setdefault(r["method"],Counter()).update(r["prediction_totals"])
    out={}
    for n,v in by_name.items():
        a=dict(v);den=v["arrival_n"]
        a.update({k[:-3]+"_mae":w/den for k,w in v.items() if k.endswith("_ae")})
        a.update({k[:-3]+"_rmse":(w/den)**.5 for k,w in v.items() if k.endswith("count_high_se") or k.endswith("count_total_se")})
        for g in ("all","mismatch","new","new_mismatch"):
            den=v[g+"_n"]
            if den:a.update({g+"_event_rate":v[g+"_events"]/den,g+"_mean_predicted":v[g+"_predicted"]/den,
                             g+"_brier":v[g+"_se"]/den,g+"_baseline_brier":v[g+"_baseline_se"]/den})
        out[n]=a
    return out


def analyze(result,scenarios,chosen):
    stats={};quality={}
    for label,(runs,ss) in base.scopes(result,scenarios).items():
        comparisons={n:first.analyze_pair(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        group={n:paired_groups(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        placement={n:paired_placement(runs,ss,chosen,n) for n in result["methods"] if n!=chosen}
        g,p=group[LATEST],placement[LATEST]
        quality[label]=dict(**first.interval_safeguards(comparisons[LATEST]),
                            **{k:p[k]["upper_95"]<=WAIT_LIMIT for k in ("ordinary_mean_wait_h","ordinary_weighted_wait_h")},
                            ordinary_p90=p["ordinary_p90_wait_h"]["upper_95"]<=1.,
                            **{k:g[k]["lower_95"]>=MATCH_MARGIN for k in (a+"_matching_rate" for a in GROUPS)},
                            **{k:g[k].get("ratio_upper_95",float("inf"))<=MOVE_MARGIN for k in (a+"_move_rate" for a in GROUPS)},
                            **{k:p[k]["lower_95"]>=MATCH_MARGIN for k in ("high_new_first_match_rate","all_new_first_match_rate","lower_new_first_match_rate")},
                            **{k:p[k].get("ratio_upper_95",float("inf"))<=MOVE_MARGIN for k in ("all_new_moves_per_100_patient_days","high_new_moves_per_100_patient_days","lower_new_moves_per_100_patient_days")})
        mechanisms={n:dict(sum_values(r["mechanism"] for r in runs if r["method"]==n)) for n in RULES}
        stats[label]=dict(**tables(runs),comparisons=comparisons,group_comparisons=group,placement_comparisons=placement,
                          mechanisms=mechanisms,predictions=prediction_summary(runs))
    s=stats["surge"];m=s["comparisons"][LATEST]["moves_per_100_patient_days"]
    w=s["comparisons"][PRIOR]["weighted_wait_h_per_applicant"];g=s["group_comparisons"][LATEST];p=s["placement_comparisons"][LATEST]
    acceptance=dict(move_superiority=m["upper_95"]<0,move_practical=-m["difference"]>=MOVE_TARGET*m["reference_mean"],
                    high_moves=g["current_high_move_rate"]["difference"]<=0,ordinary_moves=g["unprotected_move_rate"]["difference"]<=0,
                    newcomer_moves=p["all_new_moves_per_100_patient_days"]["difference"]<=0,
                    wait_retain=w["upper_95"]<0 and -w["difference"]>=WAIT_RETAIN*w["reference_mean"],quality=quality)
    return dict(chosen=chosen,scopes=stats,acceptance=acceptance,seed_clusters=len({s["seed"] for s in scenarios.values()}),bootstrap_draws=50000)


def main():
    p=ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=8);a=p.parse_args()
    d,bundle,plan=freeze()
    if a.stage=="select":
        from verify_transfer_risk import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan,a.workers);c=select(r,s)
        require(v["selection_recomputed"]==c,"Independent development selection differs")
        first.save(OUT/"selection.json",c);v["selection_sha256"]=sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Chosen",c["chosen"],"qualified",c["qualified"],flush=True)
        for n,x in c["candidates"].items():print(n,{k:v for k,v in x.items() if k!="quality"},flush=True)
    elif a.stage=="verify":
        from verify_transfer_risk import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan,a.workers);stat=analyze(r,s,c)
            first.save(OUT/f"{stage}_validation.json",v);first.save(OUT/f"{stage}_statistics.json",stat)
            print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,bundle,a.stage,a.workers,plan)


if __name__=="__main__":main()
