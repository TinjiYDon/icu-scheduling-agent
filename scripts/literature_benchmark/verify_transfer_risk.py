"""Audit physical outcomes, causal forecasts, fixed rosters and credit ledgers."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from math import isclose
from pathlib import Path

import run_transfer_risk as runner
from clinical_los_policy import conditional_release, visible_los
from evaluation import check_assignment, scenario_digest, state_rows, score_at
from multistage_policy import visible_features
from stability_model import priority_cutoff
from transfer_risk_forecast import prediction_record, evaluate_predictions
from verify_experiment import require
from verify_first_placement import placement_metrics
from verify_multistage import check_metrics


def independent_group_metrics(s,r):
    totals={g:Counter() for g in ("current_high","current_lower","protected","unprotected")}
    prev=s["initial"]
    for step in r["trace"]:
        for p,b in step["assignment"].items():
            patient=s["patients"][p];hi=score_at(patient,step["t"])>=4
            for group in ("current_high" if hi else "current_lower","protected" if hi or patient["scores"][0]>=4 else "unprotected"):
                c=totals[group];c["occupied"]+=1;c["moves"]+=p in prev and prev[p]!=b
                c["matched"]+=s["zones"][b]==patient["zone"]
        prev=step["assignment"]
    values={}
    for group,c in totals.items():
        n=c["occupied"]
        values.update({group+"_occupied":n,group+"_moves":c["moves"],group+"_matching_rate":c["matched"]/n if n else None,
                       group+"_move_rate":1200*c["moves"]/n if n else None})
    return values


def physical(rows,zones,prev,plan,q):
    by_id={r["pid"]:r for r in rows};matched={p for p,b in plan.items() if by_id[p]["zone"]==zones[b]}
    moved={p for p,b in prev.items() if plan[p]!=b};new=set(plan)-set(prev)
    high={p for p,r in by_id.items() if r["score"]>=4};protected=high|{p for p,r in by_id.items() if r["initial_score"]>=4}
    groups=dict(high=high,protected=protected,lower=by_id.keys()-high,ordinary=by_id.keys()-protected)
    risk={p:q["risk"][p][zones[b]] for p,b in plan.items()};shortage=0
    for j,w in enumerate(q["weights"]):
        for zone,cap in q["capacity"].items():
            occupied=sum(q["survival"][p][j] for p,b in plan.items() if zones[b]==zone)
            for cls,m in ((high,3),(set(by_id),1)):
                kind="high" if m==3 else "total"
                demand=sum(q["queue_demand"][p][j] for p in cls-set(plan) if by_id[p]["zone"]==zone)
                excess=occupied+demand+q["arrival_"+kind][zone][j]-1000*cap
                shortage+=w*m*sum(max(0,excess-k) for k in (0,1000,2000,4000))
    return dict(R=len(moved),D=len(plan)-len(matched),risk=sum(risk.values()),shortage=shortage,first_matches=len(new&matched),
                **{g+"_risk":sum(risk[p] for p in set(plan)&ids) for g,ids in groups.items()},
                **{g+"_matches":len(matched&ids) for g,ids in groups.items()},
                **{g+"_moves":len(moved&ids) for g,ids in groups.items()},
                **{g+"_first_matches":len(new&matched&ids) for g,ids in groups.items()})


def audit_alternative(s,rows,prev,anchor,a,q,alt,cfg,admitted,t,deferrals,available,first_available):
    zones=s["zones"];by_id={row["pid"]:row for row in rows}
    require(q is not None and alt["assignment"]==a and alt["status"] in ("FIXED","OPTIMAL","UNRESOLVED"),"Invalid solver audit")
    ref,val=physical(rows,zones,prev,anchor,q),physical(rows,zones,prev,a,q)
    require(ref==alt["reference"] and val==alt["result"],"Risk/capacity objective differs")
    held={p for p in prev if prev[p]!=anchor[p] and a[p]==prev[p]};spent=set(alt["unpaired"]);first_used=alt["first_credit_used"]
    require(held==set(alt["deferred"]) and spent<=held and len(spent)+first_used<=available and 0<=first_used<=first_available,"Deferral credit differs")
    for p in held:require(zones[prev[p]]!=by_id[p]["zone"] and deferrals[p]<cfg.max_deferrals,"Invalid repeated deferral")
    for p in spent:
        row=by_id[p];release=conditional_release(s["los_knots"],row["clinical_cdf"],t-admitted[p],[6])[0]
        require(max(row["score"],row["initial_score"])<4 and release>=.5 and q["risk"][p][zones[prev[p]]]<=5000,"Unpaired return not eligible")
    if first_used:
        require(val["ordinary_first_matches"]==ref["ordinary_first_matches"]-1,"First-match credit without actual loss")
        for p in a.keys()-prev.keys():
            row=by_id[p]
            if max(row["score"],row["initial_score"])<4 and zones[anchor[p]]==row["zone"] and zones[a[p]]!=row["zone"]:
                require(conditional_release(s["los_knots"],row["clinical_cdf"],0,[6])[0]>=.5 and q["risk"][p][zones[a[p]]]<=5000,"Ineligible first-match credit")
    for grp in ("high","protected","lower","ordinary"):
        slack=len(spent)+first_used if grp in ("lower","ordinary") else 0
        require(val[grp+"_moves"]<=ref[grp+"_moves"] and val[grp+"_matches"]>=ref[grp+"_matches"]-slack
                and val[grp+"_first_matches"]>=ref[grp+"_first_matches"]-(first_used if grp in ("lower","ordinary") else 0),"Group constraint exceeded")
    require(val["R"]<=ref["R"]-len(spent)-first_used and val["D"]<=ref["D"]+len(spent)+first_used,"Credit did not save transfers")
    if cfg.use_risk:require(10000*val["R"]+val["risk"]+1500*(len(spent)+first_used)<=10000*ref["R"]+ref["risk"],"Expected transfer objective worsened")
    for p in held-spent:
        if zones[anchor[p]]!=by_id[p]["zone"]:continue
        row=by_id[p];ward=row["zone"];category=2 if row["score"]>=4 else int(row["initial_score"]>=4);threshold=row["score"]
        def same(x):return (2 if by_id[x]["score"]>=4 else int(by_id[x]["initial_score"]>=4))==category and by_id[x]["zone"]==ward and by_id[x]["score"]>=threshold
        needs=sum(same(x) and zones[anchor[x]]==ward for x in held-spent)
        net=sum(int(zones[a[x]]==ward)-int(zones[anchor[x]]==ward) for x in a.keys()-prev.keys() if same(x))
        require(needs<=net,"Deferred return lacks same-class first match")
    require(alt["status"]=="OPTIMAL" or a==anchor,"Uncertified assignment accepted")
    return held,spent,first_used


def audit_run(s,r,d):
    n=r["method"];check_metrics(s,r)
    require(placement_metrics(s,r)==r["placement_metrics"],"New admission outcomes differ")
    require(independent_group_metrics(s,r)==r["group_metrics"],"Group outcomes differ")
    counts=Counter(trajectories=1,decisions=len(r["trace"]))
    if n not in runner.RULES and n!=runner.LATEST:return counts
    cfg=runner.RULES.get(n);zones=s["zones"];prev=dict(s["initial"]);admitted={p:0 for p in prev}
    moves,observed,deferrals=Counter(),Counter(),Counter();arrivals=[];regret=credit=first_credit=ordinary=ordinary_new=0
    prediction=runner.PREDICTOR
    for step in r["trace"]:
        t=step["t"];a=step["assignment"];prev={p:b for p,b in prev.items() if p not in step["departures"]}
        rows=state_rows(s,t,prev,admitted);visible_features(rows,s["patients"],d,admitted,prev,t);visible_los(rows,s["patients"])
        by_id={row["pid"]:row for row in rows};arrivals.append(sum(row["arrival"]==t and row["pid"] not in prev for row in rows));prediction.history_update(observed,rows,prev,t)
        g=step["guard"];h=g["transfer"];anchor=h["anchor"] if cfg else a
        q=prediction.project(rows,zones,prev,anchor,admitted,t,arrivals,observed,s["los_knots"],moves,variant=cfg.demand if cfg else "improved",actual_only=not cfg)
        require(prediction_record(q,zones,a)==h["forecast_evaluation"],"Reconstructed forecast differs")
        counts["prediction_records"]+=int(q is not None)
        if cfg:
            f=check_assignment(rows,zones,prev,s["move_budget"],a);b=check_assignment(rows,zones,prev,s["move_budget"],anchor)
            require(set(a)==set(anchor) and f[1]==b[1],"Fixed admission roster differs")
            require(all(zones[prev[p]]!=by_id[p]["zone"] or a[p]==prev[p] for p in prev),"Matched incumbent moved")
            require(all(a[p]==anchor[p] for p in prev if anchor[p]==prev[p]),"Anchor nonmover moved")
            best=priority_cutoff(rows,zones,prev)[3]
            require(best-f[1]==step["priority_loss"]==100*g["raw_loss_score"],"Priority loss differs")
            require(h["prior_regret"]==regret,"Regret ledger differs")
            cap=min(g["locked_mismatch"],g["minimum_mismatch"]+g["allowance"]+int(cfg.ordinary_credit_bp>0),g["minimum_mismatch"]+g["cumulative_limit"]-regret)
            require(h["allowance"]==cap and f[4]<=cap,"Mismatch allowance differs")
            regret+=max(0,f[4]-g["minimum_mismatch"])
            require(regret==g["cumulative_regret"] and regret<=g["cumulative_limit"],"Mismatch debt exceeded")
            ordinary+=sum(max(by_id[p]["score"],by_id[p]["initial_score"])<4 for p in a)
            ordinary_new+=sum(max(by_id[p]["score"],by_id[p]["initial_score"])<4 for p in a.keys()-prev.keys())
            limit=cfg.ordinary_credit_bp*ordinary//10000;first_limit=ordinary_new//100 if cfg.ordinary_credit_bp else 0
            available=min(1,max(0,limit-credit),max(0,cap-b[4]));first_available=min(available,max(0,first_limit-first_credit))
            require((h["credit_available"],h["credit_limit"],h["first_credit_available"],h["first_credit_limit"])==(available,limit,first_available,first_limit),"Credit availability differs")
            alt=h["alternate"]
            if alt is not None:
                held,spent,first_used=audit_alternative(s,rows,prev,anchor,a,q,alt,cfg,admitted,t,deferrals,available,first_available)
                deferrals.update(held);credit+=len(spent)+first_used;first_credit+=first_used
                counts["certified_decisions"]+=alt["status"]=="OPTIMAL";counts["unresolved"]+=alt["status"]=="UNRESOLVED"
                counts["deferrals"]+=len(held);counts["credits"]+=len(spent)+first_used
            else:require(a==anchor,"Improvement without solver")
            require(h["credit_spent"]==credit and h["first_credit_spent"]==first_credit and credit<=limit and first_credit<=first_limit,"Credit ledger differs")
            require(h["accepted"]==(a!=anchor),"Acceptance flag differs")
        moves.update(p for p,b in prev.items() if a[p]!=b);admitted.update({p:t for p in set(a)-set(prev)});prev=dict(a)
    eval_=evaluate_predictions(s,r["trace"]);saved=r["prediction_totals"]
    require(set(eval_)==set(saved) and all(isclose(v,saved[k],abs_tol=1e-8,rel_tol=1e-10) for k,v in eval_.items()),"Prediction outcomes differ")
    return counts


def audit_item(payload):
    sid,s,runs,d=payload;counts={}
    for r in runs:
        try:counts[r["method"]]=audit_run(s,r,d)
        except Exception as exc:raise AssertionError(f"{sid} / {r['method']}: {exc}") from exc
    return counts


def audit_stage(stage,d,bundle,plan,workers):
    first=runner.first;path=runner.OUT/f"{stage}.json";r=first.load(path);s=first.restore(r);manifest=r["manifest"]
    require(manifest["protocol_sha256"]==runner.sha(runner.OUT/"protocol.json") and manifest["source_sha256"]==runner.source_hashes(),"Result protocol differs")
    if stage=="development":profiles=first.load(runner.DEV)["profiles"]
    else:
        runner.gate();a,h,p=runner.cohort.verify_sealed();require(h==plan["cohort_audit_sha256"],"Independent cohort differs");profiles=p["profiles"]
        require(manifest["selection_sha256"]==runner.sha(runner.OUT/"selection.json"),"Selection seal differs")
    expected=runner.records_for(profiles,d,stage,bundle);want={x["id"]:x["sha256"] for x in expected}
    require(want==manifest["scenarios"] and {k:scenario_digest(v) for k,v in s.items()}==want,"Scenario reconstruction differs")
    lookup={}
    for run in r["runs"]:lookup.setdefault(run["scenario"],[]).append(run)
    require(set(lookup)==set(s) and all([x["method"] for x in rows]==r["methods"] for rows in lookup.values()),"Incomplete paired result")
    counts={n:Counter() for n in r["methods"]}
    with ProcessPoolExecutor(max_workers=workers,initializer=runner.init_worker) as pool:
        for results in pool.map(audit_item,((sid,scene,lookup[sid],d) for sid,scene in s.items())):
            for n,c in results.items():counts[n].update(c)
    v=dict(status="passed",stage=stage,scenarios=len(s),trajectories=len(r["runs"]),counts={n:dict(c) for n,c in counts.items()},
           result_sha256=runner.sha(path),protocol_sha256=runner.sha(runner.OUT/"protocol.json"),verifier_sha256=runner.sha(Path(__file__)))
    if stage=="development":v["selection_recomputed"]=runner.select(r,s)
    return r,s,v
