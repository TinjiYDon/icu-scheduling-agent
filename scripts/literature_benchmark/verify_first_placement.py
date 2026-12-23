"""Independent audit of first-placement trajectory, forecast and selection."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import os
import zipfile
from pathlib import Path
from statistics import mean
from time import perf_counter
import numpy as np
from ortools.sat.python import cp_model

import prepare_placement_cohort as cohort
import verify_proactive_refinement as prior
import verify_equity_refinement as equity
import verify_clinical_los_schedule as los
import verify_multistage_roster as roster
import run_first_placement as runner
from evaluation import check_assignment, scenario_digest, score_at
from multistage_forecast_v2 import arrival_mean
from proactive_refinement_policy import ProactivePolicy, ProactiveConfig
from clinical_los_policy import clinical_admission_cost, clinical_paths
from run_stability_benchmark import pressure_for
from verify_experiment import require

OUT=runner.OUT
load,digest=prior.load,prior.digest
GROUPS=equity.GROUPS
NEW_GROUPS=("all_new","high_new","lower_new","protected_new","ordinary_new")
METRICS=("admissions","first_match_rate","subsequent_moves","new_patient_periods","moves_per_100_admissions","moves_per_100_patient_days","moved_patient_rate")
KEYS=tuple(f"{g}_{k}" for g in NEW_GROUPS for k in METRICS)+("ordinary_mean_wait_h","ordinary_weighted_wait_h","ordinary_p90_wait_h")


def placement_metrics(s,run):
    steps=run["trace"];hours=s["step_hours"]
    turns={p:st["t"] for st in steps for p in st["new"]}
    records={};previous=dict(s["initial"]);moves=Counter();duration=Counter()
    for st in steps:
        actual=st["assignment"]
        for p in turns.keys() & actual.keys():
            if turns[p]==st["t"]:
                q=s["patients"][p];hi=score_at(q,st["t"])>=4
                records[p]=(hi,hi or q["scores"][0]>=4,s["zones"][actual[p]]==q["zone"])
            duration[p]+=1;moves[p]+=int(p in previous and previous[p]!=actual[p])
        previous=actual
    subsets=(set(records),{p for p,v in records.items() if v[0]},{p for p,v in records.items() if not v[0]},
             {p for p,v in records.items() if v[1]},{p for p,v in records.items() if not v[1]})
    values={}
    for g,ids in zip(NEW_GROUPS,subsets):
        n=len(ids);r=sum(moves[p] for p in ids);days=sum(duration[p] for p in ids)
        data=(n,sum(records[p][2] for p in ids)/n if n else None,r,days,
              100*r/n if n else None,2400*r/(hours*days) if days else None,sum(moves[p]>0 for p in ids)/n if n else None)
        values.update({f"{g}_{k}":v for k,v in zip(METRICS,data)})
    ordinary=[(p,q) for p,q in s["patients"].items() if not q["incumbent"] and q["scores"][0]<4]
    waits=[hours*(turns.get(p,s["horizon"])-q["arrival"]) for p,q in ordinary]
    weighted=[hours*sum(1+.1*score_at(q,t) for t in range(q["arrival"],turns.get(p,s["horizon"]))) for p,q in ordinary]
    values.update(ordinary_mean_wait_h=mean(waits) if waits else None,ordinary_weighted_wait_h=mean(weighted) if weighted else None,
                  ordinary_p90_wait_h=float(np.quantile(waits,.9)) if waits else None)
    return values


def _release(k,c,age,hs):
    base=np.interp(age,k,c);hs=np.asarray(hs)
    return np.where(hs>0,1.,0.) if base>=1 else np.clip((np.interp(age+hs,k,c)-base)/(1-base),0,1)


def _forecast(rows,zones,prev,anchor,admitted,tick,arrivals,observed,knots,adaptive):
    hs=[h for h in (1,3,6) if h<=59-tick]
    if not hs:return None
    cap=Counter(zones.values());counts=_donor_counts;total=sum(counts.values());seen=sum(observed.values()) if adaptive else 0
    prob={g:(30*counts[g]/total+(observed[g] if adaptive else 0))/(30+seen) for g in counts.keys()|observed.keys()}
    cumulative=[0.]+[arrival_mean(arrivals,len(zones),h,_model) for h in range(1,max(hs)+1)]
    increments=np.diff(cumulative)
    out={key:{g:[] for g in sorted(cap)} for key in ("arrival_high","arrival_total","arrival_count_high","arrival_count_total","static_count_high","static_count_total")}
    for ward in sorted(cap):
        for h in hs:
            alive=[]
            for k in (0,1):
                group=(ward,k);pool=_donor_survival.get(group,[1.]*7)
                alive.append(sum(increments[j-1]*prob.get(group,0.)*pool[h-j] for j in range(1,h+1)))
            ph=prob.get((ward,1),0.);pt=ph+prob.get((ward,0),0.)
            sh=counts[ward,1]/total;st=(counts[ward,0]+counts[ward,1])/total
            for key,v in zip(out,(alive[1],sum(alive),cumulative[h]*ph,cumulative[h]*pt,cumulative[h]*sh,cumulative[h]*st)):
                out[key][ward].append(round(1000*v))
    survival={r["pid"]:[round(1000*(1-v)) for v in _release(knots,r["clinical_cdf"],tick-admitted[r["pid"]] if r["pid"] in prev else 0,hs)] for r in rows}
    waiting=[r for r in rows if r["pid"] not in anchor];n_high=sum(r["score"]>=4 for r in waiting);n_low=len(waiting)-n_high
    queue={r["pid"]:[] for r in rows if r["pid"] not in prev}
    for j,h in enumerate(hs):
        available=max(0.,len(zones)-sum(survival[p][j] for p in anchor)/1000)
        expected_high=sum(x[j] for x in out["arrival_count_high"].values())/1000;expected_total=sum(x[j] for x in out["arrival_count_total"].values())/1000
        need_high=n_high+expected_high;need_low=n_low+expected_total-expected_high
        for r in rows:
            p=r["pid"]
            if p in queue:
                share=min(1.,available/max(1.,need_high)) if r["score"]>=4 else min(1.,max(0.,available-need_high)/max(1.,need_low))
                queue[p].append(round(1000*(1-float(_release(knots,r["clinical_cdf"],0,[h//2])[0]))*share))
    return dict(horizons=hs,weights=[h-(hs[j-1] if j else 0) for j,h in enumerate(hs)],capacity=dict(cap),survival=survival,queue_demand=queue,**out)


def _calibration(q,rows,zones,prev,chosen,admitted,tick,knots):
    if q is None:return None
    hs=q["horizons"];by={r["pid"]:r for r in rows}
    release={m:{g:[0]*len(hs) for g in sorted(set(zones.values()))} for m in ("clinical","score")}
    for p,b in chosen.items():
        age=tick-admitted[p] if p in prev else 0
        for m,wards in release.items():
            for j,v in enumerate(_release(knots,by[p][m+"_cdf"],age,hs)):
                wards[zones[b]][j]+=round(1000*float(v))
    return dict(horizons=hs,**{k:q[k] for k in ("arrival_count_high","arrival_count_total","static_count_high","static_count_total")},release=release)


def _errors(s,run):
    totals=Counter();n=Counter();admission={p:0 for p in s["initial"]}
    for st in run["trace"]:
        t=st["t"];admission.update({p:t for p in st["new"]});q=st["guard"]["placement"]["forecast_evaluation"]
        if q is None:continue
        for j,h in enumerate(q["horizons"]):
            for g in sorted(set(s["zones"].values())):
                new=[p for p in s["patients"].values() if not p["incumbent"] and p["zone"]==g and t<p["arrival"]<=t+h]
                high=sum(p["scores"][0]>=4 for p in new)
                released=sum(s["zones"][b]==g and admission[p]+s["patients"][p]["service_steps"]<=t+h for p,b in st["assignment"].items())
                for k,actual in (("arrival_count_high",high),("arrival_count_total",len(new)),("static_count_high",high),("static_count_total",len(new)),("clinical_release",released),("score_release",released)):
                    estimate=q["release"][k.split("_")[0]][g][j] if k.endswith("_release") else q[k][g][j]
                    totals[k]+=abs(estimate/1000-actual);n[k]+=1
    return {k:totals[k]/n[k] for k in n}


def _values(rows,groups,zones,prev,a,pressure,costs,q,mode):
    v=prior.balance._values(rows,groups,zones,prev,a,pressure,costs,"risk");pref={r["pid"]:r["zone"] for r in rows}
    matched={p for p in a.keys()-prev.keys() if zones[a[p]]==pref[p]}
    v.update(first_matches=len(matched),**{g+"_first_matches":len(matched&ids) for g,ids in groups.items()})
    penalties={}
    for kind,eligible in (("high",groups["high"]),("total",set(pref))):
        total=0
        for j,weight in enumerate(q["weights"]):
            for g,cap in q["capacity"].items():
                excess=sum(q["survival"][p][j] for p,b in a.items() if zones[b]==g)-1000*cap
                excess+=sum(q["queue_demand"][p][j] for p in eligible-a.keys() if pref[p]==g)+q["arrival_"+kind][g][j]
                total+=weight*sum(max(0,excess-k) for k in (0,1000,2000,4000))
        penalties[kind]=total
    v.update(shortage_high=penalties["high"],shortage_total=penalties["total"],shortage=3*penalties["high"]+penalties["total"])
    key=[-v["high_first_matches"],-v["first_matches"],v["shortage"]]
    if mode=="forecast":key=[key[2],*key[:2]]
    v["objective"]=key+[v["R"],v["D"],v["exposure"],v["waiting_cost"],-v["score"]]
    return v

def _bounds(rows,groups,zones,prev,anchor,clinical,plan,ref,v,cfg,cutoff,M):
    by={r["pid"]:r for r in rows};pref={p:r["zone"] for p,r in by.items()}
    incoming=plan.keys()-prev.keys();new=anchor.keys()-prev.keys();ordinary=by.keys()-prev.keys()-groups["protected"]
    severe=new&groups["protected"]
    if cutoff is None:cutoff=min((by[p]["score"] for p in clinical.keys()&ordinary),default=0)
    price=lambda ids:sum(by[p]["waiting_cost"] for p in ids&ordinary)
    require(len(plan)==len(anchor) and tuple(check_assignment(rows,zones,prev,M,plan)[4:6])==(v["D"],v["R"]) and v["R"]<=ref["R"] and v["D"]<=ref["D"],"Physical placement invariant differs")
    require(incoming&groups["protected"]==severe and severe==(clinical.keys()-prev.keys())&groups["protected"] and len(incoming&ordinary)==len(new&ordinary),"Protected roster or ordinary count differs")
    require(cfg.mode!="fixed" or incoming==new,"Fixed roster changed")
    for p,b in prev.items():
        require((cfg.mode=="joint" and anchor[p]!=b) or plan[p]==anchor[p],"Locked incumbent changed")
        require(plan[p]==b or (zones[b]!=pref[p] and zones[plan[p]]!=zones[b]),"Matched incumbent moved or same-zone transfer")
    require(all(p in plan and zones[plan[p]]==pref[p] for p in anchor.keys()&groups["protected"] if zones[anchor[p]]==pref[p]),"Protected anchor match lost")
    require(all(by[p]["score"]>=cutoff-1 for p in incoming&ordinary)
            and all(by[p]["score"]<=min((by[q]["score"] for q in incoming),default=13) for p in ordinary-incoming if by[p]["wait_steps"]>=6)
            and v["score"]>=ref["score"] and price(incoming)<=price(clinical.keys())+cfg.epsilon,"Score, age or clinical cost bound differs")
    require(all(v[g+"_moves"]<=ref[g+"_moves"] and v[g+"_matches"]>=ref[g+"_matches"] and v[g+"_first_matches"]>=ref[g+"_first_matches"] for g in groups),"Group bounds differ")
    return cutoff


def _certify(rows,groups,zones,prev,anchor,clinical,pressure,costs,q,ref,actual,cfg,cutoff):
    """Unscreened ward-domain CP model with individual lexicographic levels."""
    by={r["pid"]:r for r in rows};pref={p:r["zone"] for p,r in by.items()};caps=Counter(zones.values())
    ordinary=by.keys()-prev.keys()-groups["protected"];new=anchor.keys()-prev.keys()
    severe=new&groups["protected"];required=prev.keys()|severe
    options=(new&ordinary) if cfg.mode=="fixed" else {p for p in ordinary if by[p]["score"]>=cutoff-1}
    domain=required|options;model=cp_model.CpModel()
    x={(p,g):model.new_bool_var("") for p in sorted(domain) for g in sorted(caps)}
    chosen={p:sum(x[p,g] for g in caps) for p in domain}
    for p in domain:model.add(chosen[p]==1 if p in required else chosen[p]<=1)
    for g,n in caps.items():model.add(sum(x[p,g] for p in domain)<=n)
    for p,b in prev.items():
        if cfg.mode!="joint" or b==anchor[p]:model.add(x[p,zones[anchor[p]]]==1)
        elif zones[b]==pref[p]:model.add(x[p,pref[p]]==1)
    for p in anchor.keys()&groups["protected"]:
        if zones[anchor[p]]==pref[p]:model.add(x[p,pref[p]]==1)
    model.add(sum(chosen[p] for p in options)==len(new&ordinary))
    score=sum(by[p]["score"]*chosen[p] for p in domain-prev.keys())
    price=sum(by[p]["waiting_cost"]*chosen[p] for p in domain-prev.keys())
    model.add(score>=ref["score"])
    model.add(sum(by[p]["waiting_cost"]*chosen[p] for p in options)<=sum(by[p]["waiting_cost"] for p in clinical.keys()&ordinary)+cfg.epsilon)
    for p in ordinary:
        if by[p]["wait_steps"]>=6:
            for o in domain-prev.keys():
                if by[o]["score"]<by[p]["score"]:model.add(chosen[o]<=chosen.get(p,0))
    matched={p:x[p,pref[p]] for p in domain};moved={p:1-x[p,zones[b]] for p,b in prev.items()}
    r=sum(moved.values());d=len(anchor)-sum(matched.values());model.add(r<=ref["R"]);model.add(d<=ref["D"])
    for g,ids in groups.items():
        model.add(sum(v for p,v in moved.items() if p in ids)<=ref[g+"_moves"])
        model.add(sum(v for p,v in matched.items() if p in ids)>=ref[g+"_matches"])
        model.add(sum(v for p,v in matched.items() if p in ids and p not in prev)>=ref[g+"_first_matches"])
    hinge=[]
    for j,weight in enumerate(q["weights"]):
        for ward,cap in caps.items():
            for kind,ids,factor in (("high",groups["high"],3),("total",set(by),1)):
                pending={p for p in ids-prev.keys() if pref[p]==ward}
                excess=sum(q["survival"][p][j]*x[p,ward] for p in domain)-1000*cap+q["arrival_"+kind][ward][j]
                excess+=sum(q["queue_demand"][p][j]*(1-chosen.get(p,0)) for p in pending)
                ub=sum(q["queue_demand"][p][j] for p in pending)+q["arrival_"+kind][ward][j]
                for k in (0,1000,2000,4000):
                    v=model.new_int_var(0,max(0,ub-k),"");model.add(v>=excess-k);hinge.append(weight*factor*v)
    high=-sum(matched[p] for p in severe&groups["high"]);first=-sum(matched[p] for p in domain-prev.keys())
    shortage=sum(hinge);lead=[high,first,shortage] if cfg.objective_mode=="first" else [shortage,high,first]
    burden,disruption,_,_=costs
    exposure=sum((burden[p]*(100+pressure.get(g,0))*int(g!=pref[p])+disruption[p]*int(p in prev and g!=zones[prev[p]]))*v for (p,g),v in x.items())
    solver=cp_model.CpSolver();solver.parameters.num_search_workers=1;solver.parameters.max_time_in_seconds=20
    for i,(goal,want) in enumerate(zip([*lead,r,d,exposure,price,-score],actual["objective"],strict=True)):
        model.minimize(goal);status=solver.solve(model)
        require(status==cp_model.OPTIMAL and solver.value(goal)==want,f"Independent placement objective {i} differs: {solver.status_name(status)}")
        model.add(goal==want)


def _recovery(alt,anchor,ref,vals,cfg,counts):
    status=alt["status"];record=alt.get("recovery")
    if record is None:
        require(status=="OPTIMAL" and alt["solver"] in ("fixed","first_cp_sat"),"Unexpected solver status without recovery")
        return True
    require(alt["solver"] in ("first_cp_sat","first_reference") and set(record)=={"failed_stage","original_status","stages"}
            and record["failed_stage"] in (0,1) and record["original_status"] in ("UNKNOWN","FEASIBLE"),"Recovery header differs")
    goals=["high_first","first","shortage"] if cfg.objective_mode=="first" else ["shortage","high_first","first"]
    goals+=["moves","mismatch","exposure","price","negative_score"]
    required=goals[5:] if record["failed_stage"]==1 else goals
    stages=record["stages"];statuses=[x["status"] for x in stages]
    require(bool(stages) and len(stages)<=len(required) and all(set(x)=={"goal","status"} for x in stages)
            and [x["goal"] for x in stages]==required[:len(stages)] and all(x=="OPTIMAL" for x in statuses[:-1]),"Recovery stages differ")
    if status=="OPTIMAL":
        require(alt["solver"]=="first_cp_sat" and len(stages)==len(required) and statuses[-1]=="OPTIMAL","Recovered optimum incomplete")
        counts["placement_recovered"]+=1
        return True
    require(status=="UNRESOLVED" and alt["solver"]=="first_reference" and statuses[-1] in ("UNKNOWN","FEASIBLE")
            and alt["assignment"]==anchor and vals==ref,"Unresolved alternate modified reference")
    counts["placement_unresolved"]+=1
    return False


def _strip_time(x):
    if isinstance(x,dict):return {k:_strip_time(v) for k,v in x.items() if "seconds" not in k}
    if isinstance(x,(list,tuple)):return [_strip_time(v) for v in x]
    return x


def _confirm_ok(a,b):
    from multistage_policy import safeguarded
    eps=1e-8
    return (safeguarded(b,a) and b["ordinary_wait"]<=a["ordinary_wait"]+eps and b["new_moves"]<=a["new_moves"]+eps
            and all(b[g+"_moves"]<=a[g+"_moves"]+eps and b[g+"_matching_rate"]>=a[g+"_matching_rate"]-.005-eps for g in ("high","lower","protected","ordinary"))
            and b["first_high_rate"]>=a["first_high_rate"]-eps and b["first_all_rate"]>=a["first_all_rate"]-.005-eps
            and (b["new_moves"]<a["new_moves"]-eps or b["first_high_rate"]>a["first_high_rate"]+eps or b["moves"]<a["moves"]-eps or b["first_all_rate"]>a["first_all_rate"]+eps))


def audit_candidate(s,run,d,cfg,first_seed,counts,lookup):
    roster.check_metrics(s,run);zones=s["zones"];M=s["move_budget"];pressure=pressure_for(s,d);knots=s["los_knots"]
    observations=Counter();arrivals=[];occupancy=Counter();match_loss=Counter();low=loss=0
    sample_ticks=set(los.REPLAY_TICKS)
    for flag in ("considered","accepted"):
        sample_ticks.add(next((st["t"] for st in run["trace"] if st["guard"]["placement"][flag]),None))
    for t,rows,prev,admitted,moves,occupied,regret,step in roster.states(s,run):
        prior.previous.visible_state(s,d,rows,prev,admitted,t)
        require(all((r["clinical_cdf"],r["score_cdf"])==lookup[s["patients"][r["pid"]]["profile_id"]] for r in rows),"Individual CDF differs")
        visible=[r for r in rows if r["arrival"]==t and r["pid"] not in prev]
        observations.update((r["zone"],int(r["initial_score"]>=4)) for r in visible);arrivals.append(len(visible))
        trace=step["guard"]["placement"];anchor=trace["anchor"];base=trace["default_guard"];stats=trace["default_stats"]
        bh=base["proactive"];clinical=bh["clinical"];actual=step["assignment"]
        cf=check_assignment(rows,zones,prev,M,clinical);af=check_assignment(rows,zones,prev,M,anchor);f=check_assignment(rows,zones,prev,M,actual)
        require(f==step["f"] and len(actual)==len(anchor)==len(clinical) and f[1]>=af[1]>=cf[1],"Actual priority or occupancy differs")
        sample=s["seed"]==first_seed and t in sample_ticks
        if sample:
            p=ProactivePolicy(ProactiveConfig(300,"placement",4),pressure,d,_model,_wait,s["seed"],knots)
            p.total_occupied=occupied;p.total_regret=regret;p.total_low_admitted=low;p.total_score_loss=loss
            p.occupancy=occupancy.copy();p.move_counts=moves.copy();p.match_loss=match_loss.copy()
            replay=p.decide([dict(r) for r in rows],zones,prev,M,admitted,t,arrivals)
            require(replay==anchor and _strip_time(p.last_audit)==_strip_time(base) and _strip_time(p.last_stats)==_strip_time(stats),"Prior proactive same-state replay differs")
            counts["baseline_replays"]+=1
        groups=prior.balance._groups(rows);occupancy.update(g for p in bh["risk"] for g,ids in groups.items() if p in ids)
        require(dict(occupancy)==bh["occupancy"] and not any(bh["limits"].values()) and not any(bh["loss_after"].values()),"Prior zero-loss group ledger differs")
        match_loss=Counter(bh["loss_after"])
        pref={r["pid"]:r["zone"] for r in rows};new=anchor.keys()-prev.keys()
        expected_h=bool(new and t<59 and (any(zones[anchor[p]]!=pref[p] for p in new) or (cfg.mode!="fixed" and len(rows)>len(anchor))))
        require(trace["considered"]==expected_h,"Placement trigger differs")
        q=_forecast(rows,zones,prev,anchor,admitted,t,arrivals,observations,knots,cfg.adaptive)
        selected=anchor;confirmed=False;rejected=False
        if expected_h:
            fingerprint=sha256(json.dumps(q,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
            require(fingerprint==trace["projection_sha256"],"Visible forecast projection differs")
            ar=[dict(r) for r in rows]
            clinical_admission_cost(ar,zones,prev,admitted,t,arrivals,_model,knots,mode="clinical",horizon=48,age_weight=.10)
            costs=prior.balance._costs(s,ar,{r["pid"] for r in ar},anchor,prev,admitted,t,moves,groups["high"])
            alt=trace["alternate"];proposal=alt["assignment"]
            ref=_values(ar,groups,zones,prev,anchor,pressure,costs,q,cfg.objective_mode)
            vals=_values(ar,groups,zones,prev,proposal,pressure,costs,q,cfg.objective_mode)
            cutoff=_bounds(ar,groups,zones,prev,anchor,clinical,proposal,ref,vals,cfg,base["anchor_audit"]["low_cutoff"],M)
            require(alt["anchor"]==ref and all(alt[k]==v for k,v in vals.items()),"Physical objective/witness differs")
            certified=_recovery(alt,anchor,ref,vals,cfg,counts)
            require(vals["objective"]<=ref["objective"] and (proposal!=anchor)==(vals["objective"]<ref["objective"]),"Tie or strict improvement differs")
            if certified and (sample or "recovery" in alt):
                _certify(ar,groups,zones,prev,anchor,clinical,pressure,costs,q,ref,vals,cfg,cutoff);counts["independent_placement_optima"]+=1
                counts["independent_recovered_optima"]+=int("recovery" in alt)
            confirmed=proposal!=anchor
            if confirmed and cfg.confirm:
                require(trace["forecast_horizon"]==min(4,59-t),"Forecast horizon differs")
                unresolved=trace.get("forecast_unresolved")
                if unresolved is not None:
                    require(isinstance(unresolved,str) and ("unresolved" in unresolved.lower() or "uncertified" in unresolved.lower())
                            and unresolved.rsplit(":",1)[-1].strip() in ("UNKNOWN","FEASIBLE") and trace["forecast_validation"] is None
                            and (trace["forecast_plan"] is None or _confirm_ok(*trace["forecast_plan"])),"Forecast unresolved status differs")
                    counts["forecast_unresolved"]+=1
                    confirmed=False
                else:
                    require(trace["forecast_plan"] is not None,"Forecast confirmation absent")
                    confirmed=_confirm_ok(*trace["forecast_plan"])
                    require((trace["forecast_validation"] is not None)==confirmed,"Incorrect second forecast gate")
                    if confirmed:confirmed=_confirm_ok(*trace["forecast_validation"])
                rejected=not confirmed
                if sample:
                    from first_placement_policy import rollout_placement
                    seed=(s["seed"]*1000003+t*9176+479+40979293)%2**32
                    for key,count,seed in (("forecast_plan",4,seed),("forecast_validation",6,(seed+1357913579)%2**32)):
                        if trace[key] is not None:
                            paths=clinical_paths(rows,prev,admitted,t,arrivals,trace["forecast_horizon"],count,seed,_model,knots,"clinical",beds=len(zones))
                            values=[rollout_placement(a,rows,zones,prev,M,admitted,t,arrivals,paths,base,regret,low,loss,pressure,d,_wait) for a in (anchor,proposal)]
                            require(values==trace[key],"Paired forecast path replay differs");counts["forecast_path_replays"]+=1
            else:require(trace["forecast_plan"] is None and trace["forecast_validation"] is None and trace["forecast_horizon"]==0 and "forecast_unresolved" not in trace,"Unrequested forecast rollout")
            if confirmed:selected=proposal
            counts["projection_checks"]+=1;counts["group_and_roster_bounds"]+=1
        else:require(trace["alternate"] is None and trace["projection_sha256"] is None and trace["forecast_plan"] is None and trace["forecast_validation"] is None and trace["forecast_horizon"]==0 and "forecast_unresolved" not in trace,"Unexpected optimization")
        require(trace["accepted"]==confirmed and trace["forecast_rejected"]==rejected and actual==selected,"Placement acceptance differs")
        evaluation_q=q if cfg.adaptive else _forecast(rows,zones,prev,anchor,admitted,t,arrivals,observations,knots,True)
        require(trace["forecast_evaluation"]==_calibration(evaluation_q,rows,zones,prev,actual,admitted,t,knots),"Count or release calibration prediction differs")
        delta=max(0,f[4]-base["minimum_mismatch"]);raw=(base["priority_optimum"]-f[1])//100
        loss+=raw;low+=base["n_low_ref"];guard=step["guard"]
        exposure=sum(max(1,r["remaining_est_steps"])*(100+pressure.get(zones[actual[r["pid"]]],0)) for r in rows if r["pid"] in actual and zones[actual[r["pid"]]]!=r["zone"])
        expected=dict(regret=delta,cumulative_regret=regret+delta,credit=occupied+len(actual)-100*(regret+delta),raw_loss_score=raw,total_score_loss=loss,forecast_cost=exposure,candidate_path="first_placement" if confirmed else "placement_anchor")
        require(all(guard[k]==v for k,v in expected.items()) and all(guard[k]==v for k,v in base.items() if k not in expected and k!="proactive")
                and 0<=raw<=base["raw_loss_score"] and 0<=delta<=base["allowance"] and regret+delta<=base["cumulative_limit"] and loss<=base["cumulative_loss_limit"] and f[4]<=af[4] and f[5]<=af[5]
                and step["priority_loss"]==100*raw,"Final global/priority ledger differs")
        require(step["solver_stats"]["placement_considered"]==expected_h and step["solver_stats"]["placement_accepted"]==confirmed
                and all(step["solver_stats"][k]==v for k,v in stats.items() if k!="total_seconds"),"Final solver audit differs")
        counts["decisions"]+=1;counts["forecast_evaluation_checks"]+=1;counts["accepted_alternates"]+=int(confirmed)
    require((low,loss)==(run["metrics"]["low_admissions"],run["metrics"]["priority_loss_score"]),"Final score ledger differs")
    hs=[st["guard"]["placement"] for st in run["trace"]];alts=[h["alternate"] for h in hs if h["accepted"]]
    checks=dict(placement_considered=sum(h["considered"] for h in hs),placement_accepted=len(alts),
                roster_changes=sum(h["accepted"] and set(h["alternate"]["assignment"])!=set(h["anchor"]) for h in hs),
                same_state_moves_saved=sum(x["anchor"]["R"]-x["R"] for x in alts),
                same_state_first_high_gain=sum(x["high_first_matches"]-x["anchor"]["high_first_matches"] for x in alts),
                same_state_first_gain=sum(x["first_matches"]-x["anchor"]["first_matches"] for x in alts),
                same_state_shortage_gain=sum(x["anchor"]["shortage"]-x["shortage"] for x in alts),
                forecast_rejections=sum(h["forecast_rejected"] for h in hs),
                placement_unresolved=counts["placement_unresolved"],placement_recovered=counts["placement_recovered"],forecast_unresolved=counts["forecast_unresolved"])
    require(all(run["metrics"][k]==v for k,v in checks.items()) and run["forecast_errors"]==_errors(s,run),"Placement aggregate or observed forecast error differs")
    counts["trajectories"]+=1

def _placement_summary(runs):
    by={}
    for r in runs:by.setdefault(r["method"],[]).append(r["placement_metrics"])
    return {n:{k:mean(v) if v else None for k in KEYS for v in [[r[k] for r in rows if r[k] is not None]]} for n,rows in by.items()}


def _point(a,b,x,y,u,v):
    # The waiting-optimization guards exclude the low-tail metric added by later audit helpers.
    checks=los._quality(a,b);checks.pop("low_tail",None)
    checks.update({k:x[k]-y[k]<=.10 for k in ("ordinary_mean_wait_h","ordinary_weighted_wait_h")})
    checks["ordinary_p90"]=x["ordinary_p90_wait_h"]-y["ordinary_p90_wait_h"]<=1
    checks.update({g+"_first_match_rate":x[g+"_first_match_rate"]>=y[g+"_first_match_rate"]-.005 for g in NEW_GROUPS[:3]})
    checks.update({g+"_match":u[g+"_matching_rate"]>=v[g+"_matching_rate"]-.005 for g in GROUPS})
    checks.update({g+"_move":u[g+"_move_rate"]<=1.05*v[g+"_move_rate"] for g in GROUPS})
    checks.update({g+"_moves_per_100_patient_days":x[g+"_moves_per_100_patient_days"]<=1.05*y[g+"_moves_per_100_patient_days"] for g in NEW_GROUPS})
    return checks


def independent_selection(result,scenarios):
    scopes=equity._scopes(result,scenarios)
    tables={k:equity._summary(v) for k,v in scopes.items()};groups={k:equity._group_summary(v) for k,v in scopes.items()}
    placement={k:_placement_summary(v) for k,v in scopes.items()}
    seeds=sorted({s["seed"] for s in scenarios.values()});require(len(seeds)==12,"Unexpected development clusters")
    halves=[_placement_summary([r for r in scopes["surge"] if scenarios[r["scenario"]]["seed"] in subset]) for subset in (seeds[:6],seeds[6:])]
    ref=runner.LATEST;t=tables["surge"];p=placement["surge"]
    mv="all_new_moves_per_100_patient_days";fm="high_new_first_match_rate";wait="weighted_wait_h_per_applicant"
    candidates={}
    for name in runner.RULES:
        checks={k:_point(tables[k][name],tables[k][ref],placement[k][name],placement[k][ref],groups[k][name],groups[k][ref]) for k in tables}
        fails=sum(not v for row in checks.values() for v in row.values());drop=1-p[name][mv]/p[ref][mv];gain=p[name][fm]-p[ref][fm]
        retained=1-t[name][wait]/t[runner.PRIOR][wait];half=[1-z[name][mv]/z[ref][mv] for z in halves]
        primary=dict(new_moves=drop>=.05,moves_admissions=p[name]["all_new_moves_per_100_admissions"]<=p[ref]["all_new_moves_per_100_admissions"],
                     moved_patient=p[name]["all_new_moved_patient_rate"]<=p[ref]["all_new_moved_patient_rate"],first_high=gain>=.005,
                     wait_retain=retained>=.01,halves=min(half)>=0)
        shortfall=max(0,(.05-drop)/.05)+max(0,(.005-gain)/.005)+max(0,(.01-retained)/.01)
        candidates[name]=dict(safe=fails==0,checks=checks,failed_safeguards=fails,primary=primary,failed_primary=sum(not v for v in primary.values()),
                              new_move_reduction=drop,high_first_gain=gain,retained_wait=retained,half_new_moves=half,practical_shortfall=shortfall,
                              qualified=fails==0 and all(primary.values()),directional=fails==0 and drop>0 and gain>=0 and retained>=.01)
    ranked=sorted(candidates,key=lambda n:(candidates[n]["qualified"],candidates[n]["directional"],candidates[n]["safe"],
                  -candidates[n]["failed_primary"]-candidates[n]["failed_safeguards"],-candidates[n]["practical_shortfall"],candidates[n]["new_move_reduction"],n),reverse=True)
    chosen=ranked[0]
    return dict(chosen=chosen,qualified=candidates[chosen]["qualified"],candidates=candidates,tables=tables,group_tables=groups,placement_tables=placement)


def _paired(lookup,clusters,draw,name,ref,columns,key):
    out={}
    for metric in columns:
        pairs=[]
        for ids in clusters:
            group=[(lookup[sid,name][key].get(metric),lookup[sid,ref][key].get(metric)) for sid in ids]
            valid=[p for p in group if None not in p]
            if not valid:break
            pairs.append([mean(col) for col in zip(*valid)])
        if len(pairs)!=len(clusters):continue
        a,b=np.array(pairs).T;delta=a-b;boot=delta[draw].mean(axis=1)
        lo,hi,ci1,ci2=np.quantile(boot,[.05,.95,.025,.975]).tolist()
        row=dict(candidate_mean=float(a.mean()),reference_mean=float(b.mean()),difference=float(delta.mean()),lower_95=lo,upper_95=hi,ci95=[ci1,ci2])
        ratio=metric==los.MOVE or metric.endswith("_move_rate") or "moves_per_100" in metric
        denominators=b[draw].mean(axis=1)
        if ratio and b.mean()>0 and np.all(denominators>0):
            row.update(ratio=float(a.mean()/b.mean()),ratio_upper_95=float(np.quantile(a[draw].mean(axis=1)/denominators,.95)))
        out[metric]=row
    return out


def independent_statistics(result,scenarios,chosen):
    stats={};guards={};lookup={(r["scenario"],r["method"]):r for r in result["runs"]};seeds=sorted({z["seed"] for z in scenarios.values()})
    draw=np.random.default_rng(20261222).integers(0,len(seeds),size=(50000,len(seeds)))
    for label,runs in equity._scopes(result,scenarios).items():
        ids={r["scenario"] for r in runs};clusters=[[sid for sid in scenarios if sid in ids and scenarios[sid]["seed"]==seed] for seed in seeds]
        require(len(set(map(len,clusters)))==1 and bool(clusters[0]),"Paired cluster sizes differ")
        comparisons={n:_paired(lookup,clusters,draw,chosen,n,equity.PAIR_METRICS,"metrics") for n in result["methods"] if n!=chosen}
        groups={n:_paired(lookup,clusters,draw,chosen,n,equity.GROUP_KEYS,"group_metrics") for n in result["methods"] if n!=chosen}
        placements={n:_paired(lookup,clusters,draw,chosen,n,KEYS,"placement_metrics") for n in result["methods"] if n!=chosen}
        samples=[r["forecast_errors"] for r in runs if r["method"]==chosen]
        stats[label]=dict(summary=equity._summary(runs),group_summary=equity._group_summary(runs),placement_summary=_placement_summary(runs),
                           comparisons=comparisons,group_comparisons=groups,placement_comparisons=placements,forecast_errors={k:mean(x[k] for x in samples) for k in samples[0]})
        p=placements[runner.LATEST];g=groups[runner.LATEST];checks=equity._interval_checks(comparisons[runner.LATEST]);checks.pop("low_tail",None)
        checks.update({k:p[k]["upper_95"]<=.10 for k in ("ordinary_mean_wait_h","ordinary_weighted_wait_h")})
        checks["ordinary_p90"]=p["ordinary_p90_wait_h"]["upper_95"]<=1
        checks.update({x+"_first_match_rate":p[x+"_first_match_rate"]["lower_95"]>=-.005 for x in NEW_GROUPS[:3]})
        checks.update({x+"_match":g[x+"_matching_rate"]["lower_95"]>=-.005 for x in GROUPS})
        checks.update({x+"_move":g[x+"_move_rate"]["ratio_upper_95"]<=1.05 for x in GROUPS})
        checks.update({x+"_moves_per_100_patient_days":p[x+"_moves_per_100_patient_days"]["ratio_upper_95"]<=1.05 for x in NEW_GROUPS})
        guards[label]=checks
    s=stats["surge"];p=s["placement_comparisons"][runner.LATEST];mv=p["all_new_moves_per_100_patient_days"];fm=p["high_new_first_match_rate"]
    wait=s["comparisons"][runner.PRIOR]["weighted_wait_h_per_applicant"];adm=p["all_new_moves_per_100_admissions"];moved=p["all_new_moved_patient_rate"]
    acceptance=dict(new_move_superiority=mv["upper_95"]<0,new_move_practical=-mv["difference"]>=.05*mv["reference_mean"],
                    moves_per_admission=adm["difference"]<=0 and adm["ratio_upper_95"]<=1.05,
                    moved_patient=moved["difference"]<=0 and moved["upper_95"]<=.005,
                    high_first_superiority=fm["lower_95"]>0,high_first_practical=fm["difference"]>=.005,
                    wait_retain=wait["upper_95"]<0 and -wait["difference"]>=.01*wait["reference_mean"],quality=guards)
    return dict(chosen=chosen,scopes=stats,acceptance=acceptance,seed_clusters=len(seeds),bootstrap_draws=50000)


def _authenticate_interruption(plan):
    archive=OUT/"interrupted"
    protocol_path=archive/"original_protocol.json";checkpoint=archive/"development_checkpoint.jsonl"
    require(digest(protocol_path)==plan["interrupted_protocol_sha256"] and digest(checkpoint)==plan["interrupted_checkpoint_sha256"],"Interrupted evidence hash differs")
    old=load(protocol_path);old_sources=old["source_sha256"];changed={"first_placement_solver.py","first_placement_policy.py","run_first_placement.py"}
    require(all(digest(archive/n)==old_sources[n] for n in changed)
            and all(plan["source_sha256"][n]==v for n,v in old_sources.items() if n not in changed),"Interrupted source snapshot differs")
    require(plan["interrupted_completed_scenarios"]==68 and all(old[k]==json.loads(json.dumps(plan[k])) for k in old if k!="source_sha256"),"Interrupted pre-recovery study design differs")
    return old,checkpoint


def _interrupted_runs(result,plan,old,checkpoint):
    current={(r["scenario"],r["method"]):r for r in result["runs"]};seen=set();manifest=result["manifest"]
    with checkpoint.open(encoding="utf-8") as stream:
        header=json.loads(next(stream))
        require(header["protocol_sha256"]==plan["interrupted_protocol_sha256"] and header["source_sha256"]==old["source_sha256"]
                and header["selection_sha256"] is None and header["methods"]==manifest["methods"]
                and header["scenarios"]==manifest["scenarios"] and header["archived_controls"]==manifest["archived_controls"],"Interrupted manifest differs")
        for line in stream:
            if not line.strip():continue
            rec=json.loads(line);sid=rec["id"]
            require(sid not in seen and sid in manifest["scenarios"] and len(rec["runs"])==len(runner.RULES)
                    and {r["method"] for r in rec["runs"]}==set(runner.RULES),"Duplicate or partial interrupted scenario")
            seen.add(sid)
            for r in rec["runs"]:
                require(r["scenario"]==sid and len(r["trace"])==60 and r["metrics"]["fallback_count"]==0,"Interrupted trace invalid")
                require(all(st["guard"]["placement"]["alternate"] is None or st["guard"]["placement"]["alternate"]["status"]=="OPTIMAL" for st in r["trace"]),"Interrupted certificate invalid")
                r["metrics"].update(placement_unresolved=0,placement_recovered=0,forecast_unresolved=0)
                require(current[sid,r["method"]]==r,"Reused interrupted trajectory changed")
    require(len(seen)==plan["interrupted_completed_scenarios"],"Interrupted scenario count differs")
    return len(seen)


def authenticate(stage,d,bundle,plan):
    dev=stage=="development"
    old_protocol,checkpoint=_authenticate_interruption(plan)
    require(json.loads(json.dumps(plan))==load(OUT/"protocol.json") and plan["design"]==d and plan["source_sha256"]==runner.source_hashes()
            and all(digest(Path(__file__).with_name(k))==v for k,v in plan["source_sha256"].items())
            and plan["controls"]==list(runner.CONTROLS) and plan["rules"]=={n:asdict(c) for n,c in runner.RULES.items()}
            and (plan["move_target"],plan["first_target"],plan["ordinary_wait_limit"],plan["match_margin"],plan["move_margin"],plan["wait_retain"])==(.05,.005,.10,-.005,1.05,.01),"Frozen protocol differs")
    for key,file in (("previous_protocol_sha256","protocol.json"),("previous_selection_sha256","selection.json"),("previous_result_sha256","confirmation.json"),
                     ("previous_validation_sha256","confirmation_validation.json"),("previous_clarification_sha256","protocol_clarification.json")):
        require(plan[key]==digest(runner.prior.OUT/file),"Previous archive evidence differs")
    old_audit=load(runner.prior.OUT/"confirmation_validation.json");old_choice=load(runner.prior.OUT/"selection.json")
    require(old_audit["status"]=="passed" and old_audit["result_sha256"]==plan["previous_result_sha256"]
            and old_audit["protocol_sha256"]==plan["previous_protocol_sha256"] and old_choice["chosen"]==runner.LATEST
            and old_audit["selection_sha256"]==plan["previous_selection_sha256"] and old_audit["verifier_sha256"]==digest(Path(prior.__file__)),"Prior archive validation differs")
    audit_hash=digest(OUT/"cohort_audit.json");audit=load(OUT/"cohort_audit.json")
    require(plan["cohort_audit_sha256"]==audit_hash and (OUT/"cohort_audit.sha256").read_text().split()==[audit_hash,"cohort_audit.json"]
            and audit["files"][runner.TEST.stem]["sha256"]==plan["sealed_test_sha256"],"Cohort seal differs")
    ba,ba_hash,keys,payload=cohort.verify_prior()
    require(audit["prior_balanced_audit_sha256"]==ba_hash and audit["prior_balanced_files"]==ba["files"]
            and all(audit[k]==ba[k] for k in cohort.CHAIN_KEYS+cohort.PROTOCOL_KEYS) and audit["eleventh_profiles_reconstructed"]==1328
            and audit["exact_eleventh_reconstruction"] and audit["disjoint_subjects"] and audit["uses_no_post_h24_predictors"]
            and (audit["candidate_rank_start"],audit["candidate_rank_end"],audit["candidate_count"])==(32501,35500,3000)
            and digest(runner.DEV)==plan["development_cohort_sha256"],"Independent cohort provenance differs")
    names=list(runner.CONTROLS);choice=None
    if dev:names.extend(runner.RULES)
    else:
        choice=runner.gate();v=load(OUT/"development_validation.json")
        require(v["verifier_sha256"]==digest(Path(__file__)) and choice["chosen"] in runner.RULES,"Development gate verifier differs")
        names.append(choice["chosen"]);audit,_,payload=cohort.verify_sealed()
        # This source check is deliberately below the authenticated development gate.
        base=cohort.los.base
        with zipfile.ZipFile(base.ARCHIVE) as archive:
            infos={n:archive.getinfo(v["member"]) for n,v in audit["source_members"].items()}
            require({n:base.source_metadata(v) for n,v in infos.items()}==audit["source_members"],"Source ZIP directory differs")
            excluded,exclusions=base.excluded_subjects();counts=Counter()
            stays=base.choose_stays(archive,infos["icustays"],excluded,35500,counts)
            require(len(excluded)==202 and exclusions==audit["exclusions"] and len(stays)==35500 and list(stays)==sorted(stays)
                    and not stays.keys()&excluded and dict(counts)==audit["selection_counts"],"Raw subject rank frame differs")
    beds,seeds,layout,levels=runner.SPECS[stage];spec=dict(beds=list(beds),seeds=list(seeds),layout=layout,loads=list(levels))
    require(spec==plan["stages"][stage] and len(beds)*len(seeds)*len(levels)=={"development":96,"confirmation":192,"capacity_sensitivity":16}[stage],"Frozen grid differs")
    require(plan["prediction_selection_sha256"]==digest(runner.prior.balance.equity.churn.los.PREDICTION),"Prediction selection differs")
    hashes,lookup=los._grid(payload["profiles"],d,bundle,spec)
    manifest=dict(protocol_sha256=digest(OUT/"protocol.json"),source_sha256=plan["source_sha256"],selection_sha256=None if dev else digest(OUT/"selection.json"),
                  methods=names,scenarios=hashes,archived_controls=plan["previous_result_sha256"] if dev else None,
                  interrupted_checkpoint_sha256=plan["interrupted_checkpoint_sha256"] if dev else None)
    result=load(OUT/f"{stage}.json");require(result["manifest"]==manifest and result["stage"]==stage and result["methods"]==names,"Result manifest differs")
    scenarios={}
    for item in result["scenarios"]:
        sid,s=item["id"],item["scenario"];s["zones"]={int(k):v for k,v in s["zones"].items()}
        require(sid not in scenarios and hashes[sid]==item["sha256"]==scenario_digest(s),"Scenario reconstruction differs")
        ids={p["profile_id"] for p in s["patients"].values()};require(len(ids)==len(s["patients"]) and ids<=lookup.keys(),"Profile identifiers differ")
        scenarios[sid]=s
    pairs={(sid,n) for sid in hashes for n in names}
    require(scenarios.keys()==hashes.keys() and len(result["runs"])==len(pairs) and {(r["scenario"],r["method"]) for r in result["runs"]}==pairs,"Incomplete paired grid")
    archived={}
    if dev:
        _interrupted_runs(result,plan,old_protocol,checkpoint)
        old=load(runner.prior.OUT/"confirmation.json")
        require(all(old["manifest"]["scenarios"].get(sid)==h for sid,h in hashes.items()) and set(old["methods"])==set(runner.CONTROLS),"Archived control manifest differs")
        archived={(r["scenario"],r["method"]):r for r in old["runs"] if r["scenario"] in hashes}
        require(archived.keys()=={(sid,n) for sid in hashes for n in runner.CONTROLS},"Archived control grid differs")
    return result,scenarios,lookup,archived,choice


def _init():
    global _model,_wait,_donor_counts,_donor_survival
    _model=roster.load_training_forecast_v2();_wait=load(roster.FIFTH.parent/"protocol.json")["forecast"]
    pools={}
    for g,s,d in zip(_model._zones,_model._scores,_model._durations):pools.setdefault((g,int(s[0]>=4)),[]).append(d)
    _donor_counts=Counter({g:len(v) for g,v in pools.items()})
    _donor_survival={g:[sum(d>h for d in ds)/len(ds) for h in range(7)] for g,ds in pools.items()}


def _job(job):
    stage,sid,s,runs,d,first_seed,lookup,archived=job;counts={}
    for r in runs:
        n=r["method"];c=counts[n]=Counter()
        try:
            if (sid,n) in archived:
                require({k:v for k,v in r.items() if k!="placement_metrics"}==archived[sid,n],"Archived first placement control differs")
                roster.check_metrics(s,r);c["trajectories"]+=1;c["decisions"]+=len(r["trace"]);c["archived_controls_recomputed"]+=1
            elif n in runner.CONTROLS:
                prior._audit_run(s,r,d,runner.prior,_model,_wait,first_seed,c,lookup,{})
            else:audit_candidate(s,r,d,runner.RULES[n],first_seed,c,lookup)
            require(placement_metrics(s,r)==r["placement_metrics"] and equity.independent_group_metrics(s,r)==r["group_metrics"],"Realized first placement or group metrics differ")
            c["placement_metrics_recomputed"]+=1
        except Exception as exc:raise AssertionError(f"{stage} / {sid} / {n}: {exc}") from exc
    return counts


def audit_stage(stage,d,bundle,plan):
    start=perf_counter();result,scenarios,lookup,archived,choice=authenticate(stage,d,bundle,plan)
    counters={n:Counter() for n in result["methods"]};first_seed=min(s["seed"] for s in scenarios.values());grouped={sid:[] for sid in scenarios}
    for r in result["runs"]:grouped[r["scenario"]].append(r)
    def jobs():
        for sid,s in scenarios.items():
            local={p["profile_id"]:lookup[p["profile_id"]] for p in s["patients"].values()}
            old={(sid,n):archived[sid,n] for n in counters if (sid,n) in archived}
            yield stage,sid,s,grouped[sid],d,first_seed,local,old
    with ProcessPoolExecutor(max_workers=min(6,max(1,int(os.getenv("PLACEMENT_AUDIT_WORKERS","6")))),initializer=_init) as pool:
        for i,counts in enumerate(pool.map(_job,jobs()),1):
            require(counts.keys()==counters.keys(),"Incomplete scenario audit")
            for n,c in counts.items():counters[n].update(c)
            if i%8==0:print("Verified",stage,i,"/",len(scenarios),"scenarios",round(perf_counter()-start,1),"s",flush=True)
    require(equity._summary(result["runs"])==result["summary"] and equity._group_summary(result["runs"])==result["group_summary"]
            and _placement_summary(result["runs"])==result["placement_summary"],"Independent summaries differ")
    decisions=sum(s["horizon"] for s in scenarios.values())
    for n,c in counters.items():
        require(c["trajectories"]==c["placement_metrics_recomputed"]==len(scenarios) and c["decisions"]==decisions,"Incomplete verification")
        if n in runner.RULES:
            require(c["forecast_evaluation_checks"]==decisions and c["projection_checks"]==c["group_and_roster_bounds"]
                    and c["baseline_replays"]>0 and c["independent_placement_optima"]>0
                    and c["independent_recovered_optima"]==c["placement_recovered"],"Incomplete candidate checks")
        elif stage=="development":require(c["archived_controls_recomputed"]==len(scenarios),"Incomplete archive checks")
    manifest=result["manifest"];total=sum(counters.values(),Counter())
    report=dict(status="passed",stage=stage,scenarios=len(scenarios),profiles_available=len(lookup),by_method=counters,**total,
                protocol_sha256=manifest["protocol_sha256"],selection_sha256=manifest["selection_sha256"],verifier_sha256=digest(Path(__file__)),
                result_sha256=digest(OUT/f"{stage}.json"),cohort_audit_sha256=digest(OUT/"cohort_audit.json"))
    if stage=="development":
        report["interrupted_scenarios_recomputed"]=plan["interrupted_completed_scenarios"]
        choice=independent_selection(result,scenarios);require(choice==runner.select(result,scenarios),"Independent selection differs")
        report["selection_recomputed"]=choice
    else:
        stats=independent_statistics(result,scenarios,choice["chosen"]);require(stats==runner.analyze(result,scenarios,choice["chosen"]),"Independent formal statistics differ")
        report["acceptance_recomputed"]=stats["acceptance"]
        report["primary_pairs_recomputed"]={label:{ref:{**{k:t["comparisons"][ref][k] for k in (los.WAIT,los.MOVE)},
                    **{k:t["placement_comparisons"][ref][k] for k in ("all_new_moves_per_100_patient_days","high_new_first_match_rate","ordinary_mean_wait_h")}} for ref in runner.CONTROLS} for label,t in stats["scopes"].items()}
    report["audit_seconds"]=perf_counter()-start
    print("Verified",stage,len(scenarios),"scenarios",dict(total),flush=True)
    return result,scenarios,report






