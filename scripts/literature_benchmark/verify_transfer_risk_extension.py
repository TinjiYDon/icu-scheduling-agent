"""Audit the flexible score-stratified matching and the new validation stage."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from math import isclose
from pathlib import Path

import run_transfer_risk_extension as runner
import verify_transfer_risk as old
from clinical_los_policy import conditional_release,visible_los
from evaluation import check_assignment,state_rows,scenario_digest
from multistage_policy import visible_features
from stability_model import priority_cutoff
from transfer_risk_forecast import prediction_record,evaluate_predictions
from verify_experiment import require


def alternative(s,rows,prev,anchor,a,q,alt,cfg,admitted,t,deferrals,available,first_available):
    zones=s["zones"];by_id={r["pid"]:r for r in rows};new=set(a)-set(prev)
    ref,val=old.physical(rows,zones,prev,anchor,q),old.physical(rows,zones,prev,a,q)
    require(alt["assignment"]==a and ref==alt["reference"] and val==alt["result"],"Flexible objective differs")
    held={p for p in prev if prev[p]!=anchor[p] and a[p]==prev[p]};spent=set(alt["unpaired"]);first=alt["first_credit_used"]
    require(held==set(alt["deferred"]) and spent<=held and len(spent)+first<=available and 0<=first<=first_available,"Flexible credit differs")
    require(all(zones[prev[p]]!=by_id[p]["zone"] and deferrals[p]<cfg.max_deferrals for p in held),"Invalid deferral")
    def category(p):return 2 if by_id[p]["score"]>=4 else int(by_id[p]["initial_score"]>=4)
    def short(p):return (conditional_release(s["los_knots"],by_id[p]["clinical_cdf"],t-admitted[p] if p in prev else 0,[6])[0]>=.2
                        and q["risk"][p][zones[a[p]]]<=3500)
    require(all(category(p)==0 and short(p) and zones[anchor[p]]==by_id[p]["zone"] for p in spent),"Unpaired credit not eligible")
    candidates=[p for p in new if category(p)==0 and zones[anchor[p]]==by_id[p]["zone"] and zones[a[p]]!=by_id[p]["zone"] and short(p)]
    tokens=candidates if first else [None]
    require(not first or val["ordinary_first_matches"]==ref["ordinary_first_matches"]-1,"First credit lacks actual loss")
    returns={p for p in held-spent if zones[anchor[p]]==by_id[p]["zone"]}
    def prefix_ok(token):
        for ward,cls in {(by_id[p]["zone"],category(p)) for p in new|returns}:
            incoming={p for p in new if by_id[p]["zone"]==ward and category(p)==cls}
            deferred={p for p in returns if by_id[p]["zone"]==ward and category(p)==cls}
            for threshold in {by_id[p]["score"] for p in incoming|deferred}:
                chosen={p for p in incoming if by_id[p]["score"]>=threshold}
                gain=sum(int(zones[a[p]]==ward)-int(zones[anchor[p]]==ward) for p in chosen)
                need=sum(by_id[p]["score"]>=threshold for p in deferred)
                if need>gain+int(token in chosen):return False
        return True
    require(any(prefix_ok(p) for p in tokens),"Ward/class score-prefix match constraint failed")
    for g in ("high","protected","lower","ordinary"):
        slack=len(spent)+first if g in ("lower","ordinary") else 0
        require(val[g+"_moves"]<=ref[g+"_moves"] and val[g+"_matches"]>=ref[g+"_matches"]-slack
                and val[g+"_first_matches"]>=ref[g+"_first_matches"]-(first if g in ("lower","ordinary") else 0),"Flexible group bounds differ")
    require(val["R"]<=ref["R"]-len(spent)-first and val["D"]<=ref["D"]+len(spent)+first,"No actual transfer saving for credit")
    require(10000*val["R"]+val["risk"]+1500*(len(spent)+first)<=10000*ref["R"]+ref["risk"],"Expected transfer objective worsened")
    require(alt["status"] in ("OPTIMAL","FIXED","UNRESOLVED") and (alt["status"]=="OPTIMAL" or a==anchor),"Uncertified assignment accepted")
    return held,spent,first


def audit_run(s,r,d):
    if r["method"] not in runner.NEW:return old.audit_run(s,r,d)
    old.check_metrics(s,r);require(old.placement_metrics(s,r)==r["placement_metrics"] and old.independent_group_metrics(s,r)==r["group_metrics"],"Group/admission metric differs")
    cfg=runner.NEW[r["method"]];base=runner.base;zones=s["zones"];prev=dict(s["initial"]);admitted={p:0 for p in prev}
    counts=Counter(trajectories=1,decisions=len(r["trace"]));moves,observed,deferrals=Counter(),Counter(),Counter()
    arrivals=[];regret=credit=first_credit=ordinary=ordinary_new=0
    for step in r["trace"]:
        t=step["t"];a=step["assignment"];prev={p:b for p,b in prev.items() if p not in step["departures"]}
        rows=state_rows(s,t,prev,admitted);visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        by_id={row["pid"]:row for row in rows};arrivals.append(sum(row["arrival"]==t and row["pid"] not in prev for row in rows));base.PREDICTOR.history_update(observed,rows,prev,t)
        g=step["guard"];h=g["transfer"];anchor=h["anchor"]
        q=base.PREDICTOR.project(rows,zones,prev,anchor,admitted,t,arrivals,observed,s["los_knots"],moves,variant=cfg.demand)
        require(prediction_record(q,zones,a)==h["forecast_evaluation"],"Flexible forecast differs");counts["prediction_records"]+=int(q is not None)
        f=check_assignment(rows,zones,prev,s["move_budget"],a);b=check_assignment(rows,zones,prev,s["move_budget"],anchor)
        require(set(a)==set(anchor) and f[1]==b[1] and all(a[p]==prev[p] for p in prev if zones[prev[p]]==by_id[p]["zone"] or anchor[p]==prev[p]),"Roster/bed lock differs")
        require(priority_cutoff(rows,zones,prev)[3]-f[1]==step["priority_loss"]==100*g["raw_loss_score"],"Priority differs")
        cap=min(g["locked_mismatch"],g["minimum_mismatch"]+g["allowance"]+int(cfg.ordinary_credit_bp>0),g["minimum_mismatch"]+g["cumulative_limit"]-regret)
        require(h["prior_regret"]==regret and h["allowance"]==cap and f[4]<=cap,"Mismatch bounds differ")
        regret+=max(0,f[4]-g["minimum_mismatch"]);require(regret==g["cumulative_regret"] and regret<=g["cumulative_limit"],"Regret differs")
        ordinary+=sum(max(by_id[p]["score"],by_id[p]["initial_score"])<4 for p in a)
        ordinary_new+=sum(max(by_id[p]["score"],by_id[p]["initial_score"])<4 for p in a.keys()-prev.keys())
        limit=cfg.ordinary_credit_bp*ordinary//10000;first_limit=cfg.ordinary_first_bp*ordinary_new//10000
        available=min(1,max(0,limit-credit),max(0,cap-b[4]));first_available=min(available,max(0,first_limit-first_credit))
        require((h["credit_available"],h["credit_limit"],h["first_credit_available"],h["first_credit_limit"])==(available,limit,first_available,first_limit),"Credit availability differs")
        alt=h["alternate"]
        if alt is not None:
            require(q is not None,"Terminal solver used a forecast")
            held,spent,first=alternative(s,rows,prev,anchor,a,q,alt,cfg,admitted,t,deferrals,available,first_available)
            deferrals.update(held);credit+=len(spent)+first;first_credit+=first
            counts["certified_decisions"]+=alt["status"]=="OPTIMAL";counts["unresolved"]+=alt["status"]=="UNRESOLVED";counts["deferrals"]+=len(held);counts["credits"]+=len(spent)+first
        else:require(a==anchor,"Change without alternate")
        require(h["accepted"]==(a!=anchor) and h["credit_spent"]==credit<=limit and h["first_credit_spent"]==first_credit<=first_limit,"Credit or acceptance differs")
        moves.update(p for p,b in prev.items() if a[p]!=b);admitted.update({p:t for p in set(a)-set(prev)});prev=dict(a)
    ev=evaluate_predictions(s,r["trace"]);saved=r["prediction_totals"]
    require(set(ev)==set(saved) and all(isclose(v,saved[k],rel_tol=1e-10,abs_tol=1e-8) for k,v in ev.items()),"Prediction outcome differs")
    return counts


def item(payload):
    sid,s,runs,d=payload;counts={}
    for r in runs:
        try:counts[r["method"]]=audit_run(s,r,d)
        except Exception as exc:raise AssertionError(f"{sid} / {r['method']}: {exc}") from exc
    return counts


def audit_stage(stage,d,bundle,plan,workers):
    base=runner.base;first=base.first;path=runner.OUT/f"{stage}.json";r=first.load(path);s=first.restore(r);manifest=r["manifest"]
    require(manifest["protocol_sha256"]==base.sha(runner.OUT/"protocol.json") and manifest["source_sha256"]==runner.sources(),"Flexible protocol differs")
    if stage=="development":profiles=first.load(base.DEV)["profiles"]
    else:
        runner.gate();a,h,p=base.cohort.verify_sealed();require(h==plan["cohort_audit_sha256"],"Independent cohort differs");profiles=p["profiles"]
        require(manifest["selection_sha256"]==base.sha(runner.OUT/"selection.json"),"Selection seal differs")
    expected=base.records_for(profiles,d,stage,bundle);want={x["id"]:x["sha256"] for x in expected}
    require(want==manifest["scenarios"] and {k:scenario_digest(v) for k,v in s.items()}==want,"Scenario reconstruction differs")
    lookup={};counts={n:Counter() for n in r["methods"]}
    for run in r["runs"]:lookup.setdefault(run["scenario"],[]).append(run)
    require(set(lookup)==set(s) and all([x["method"] for x in rows]==r["methods"] for rows in lookup.values()),"Paired result incomplete")
    if stage=="development":
        require(base.gate() and base.sha(base.OUT/"development.json")==plan["previous_result_sha256"],"Previous development differs")
        archive=first.load(base.OUT/"development.json");refs={(x["scenario"],x["method"]):x for x in archive["runs"]}
        for sid,rows in lookup.items():
            for x in rows:
                if x["method"] not in runner.NEW:
                    require(x==refs[sid,x["method"]],"Previously verified development trajectory changed")
                    counts[x["method"]].update(trajectories=1,decisions=len(x["trace"]),archived=1)
        del archive,refs
        lookup={sid:[x for x in rows if x["method"] in runner.NEW] for sid,rows in lookup.items()}
    with ProcessPoolExecutor(max_workers=workers,initializer=base.init_worker) as pool:
        for values in pool.map(item,((sid,scene,lookup[sid],d) for sid,scene in s.items())):
            for n,c in values.items():counts[n].update(c)
    v=dict(status="passed",stage=stage,scenarios=len(s),trajectories=len(r["runs"]),counts={n:dict(c) for n,c in counts.items()},
           result_sha256=base.sha(path),protocol_sha256=base.sha(runner.OUT/"protocol.json"),verifier_sha256=base.sha(Path(__file__)))
    if stage=="development":v["selection_recomputed"]=runner.select(r,s)
    return r,s,v
