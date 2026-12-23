"""Independent audit of second-round proactive placement and bounded high deferral."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from pathlib import Path
from time import perf_counter
import json
import os

from ortools.sat.python import cp_model

import verify_balanced_refinement as balance
import verify_churn_refinement as previous
import verify_clinical_los_schedule as los
import verify_equity_refinement as equity
import verify_multistage_roster as roster
from clinical_los_policy import ClinicalConfig
from evaluation import check_assignment, scenario_digest
from run_stability_benchmark import pressure_for
from verify_experiment import require

OUT = balance.OUT / "proactive"
DEV, TEST = balance.DEV, balance.TEST
load, digest = balance.load, balance.digest
GROUPS, GROUP_KEYS = balance.GROUPS, balance.GROUP_KEYS
_groups, _costs, _verify_risk = balance._groups, balance._costs, balance._verify_risk


def _values(rows, groups, zones, prev, assignment, pressure, costs, destination):
    result=balance._values(rows,groups,zones,prev,assignment,pressure,costs,"risk")
    pref={r["pid"]:r["zone"] for r in rows}
    extra=sum(round(1000*(1-costs[2][p])*destination.get(zones[b],0)) for p,b in assignment.items()
              if p in groups["protected"] and pref[p]!=zones[b])
    result["pressure_cost"]=extra
    result["proactive_cost"]=result["exposure"]+extra
    result["objective"][4]=result["proactive_cost"]
    return result


def _eligibility(rows,zones,prev,risk,groups,costs,high_slack,release_min):
    preferred={r["pid"]:r["zone"] for r in rows}
    matched={p for p,b in risk.items() if p in groups["protected"] and zones[b]==preferred[p]}
    movers={p for p,b in prev.items() if zones[risk[p]]!=zones[b]}
    eligible={p for p in matched & groups["high"] & movers if high_slack and costs[2][p]>=release_min}
    return matched,movers,eligible


def _certify(rows,zones,prev,risk,pressure,destination,groups,costs,cfg,cutoff,high_slack,low_slack,mismatch,base,actual):
    """Unreduced full ward assignment with independently specified lexicographic levels."""
    by_id={r["pid"]:r for r in rows};pref={p:r["zone"] for p,r in by_id.items()}
    pending=by_id.keys()-prev.keys();severe=(risk.keys()-prev.keys()) & groups["protected"]
    ordinary=pending-groups["protected"];new_low=risk.keys() & ordinary
    options={p for p in ordinary if by_id[p]["score"]>=cutoff-1}
    required=prev.keys() | severe;domain=required | options
    matched_protected,risk_movers,eligible=_eligibility(rows,zones,prev,risk,groups,costs,high_slack,cfg.release_min)
    model=cp_model.CpModel();caps=Counter(zones.values())
    x={(p,g):model.new_bool_var("") for p in sorted(domain) for g in caps}
    selected={p:sum(x[p,g] for g in caps) for p in domain}
    for p in domain:model.add(selected[p]==1 if p in required else selected[p]<=1)
    for g,n in caps.items():model.add(sum(x[p,g] for p in domain)<=n)
    for p in matched_protected-eligible:model.add(x[p,pref[p]]==1)
    for p,b in prev.items():
        if zones[b]==pref[p]:model.add(x[p,pref[p]]==1)
    model.add(sum(selected[p] for p in options)==len(new_low))
    new=domain-prev.keys();price=sum(by_id[p]["waiting_cost"]*selected[p] for p in new)
    score=sum(by_id[p]["score"]*selected[p] for p in new)
    model.add(price<=base["waiting_cost"]+cfg.epsilon);model.add(score>=base["score"])
    for p in ordinary:
        if by_id[p]["wait_steps"]>=6:
            for q in new:
                if by_id[q]["score"]<by_id[p]["score"]:model.add(selected[q]<=selected.get(p,0))
    moved={p:1-x[p,zones[b]] for p,b in prev.items()};matched={p:x.get((p,pref[p]),0) for p in domain}
    r=sum(moved.values());d=len(risk)-sum(matched.values());ms={}
    for key,group in groups.items():
        model.add(sum(v for p,v in moved.items() if p in group)<=base[key+"_moves"])
        ms[key]=sum(v for p,v in matched.items() if p in group)
        model.add(ms[key]>=base[key+"_matches"]-(low_slack if key in ("lower","ordinary") else high_slack))
    burden,disruption,release,_=costs
    if (mismatch or eligible) and base["high_moves"]:
        defer=model.new_bool_var("")
        model.add(d<=base["D"]+mismatch*defer)
        model.add(r<=base["R"]-defer)
        model.add(sum(v for p,v in moved.items() if p in groups["high"])<=base["high_moves"]-defer)
        model.add(sum(1-matched[p] for p in eligible)<=high_slack*defer)
        for p in risk_movers & groups["high"]:
            if release[p]<cfg.release_min:model.add(moved[p]>=defer)
        for p in eligible:model.add(moved[p]==matched[p])
    else:model.add(d<=base["D"])
    cost=sum(((burden[p]*(100+pressure.get(g,0))+(round(1000*(1-release[p])*destination.get(g,0)) if p in groups["protected"] else 0))*int(g!=pref[p])
              +disruption[p]*int(p in prev and g!=zones[prev[p]]))*v for (p,g),v in x.items())
    goals=(r,d,-ms["high"],-ms["protected"],cost,price,-score)
    solver=cp_model.CpSolver();solver.parameters.num_search_workers=1;solver.parameters.max_time_in_seconds=20
    for i,(obj,want) in enumerate(zip(goals,actual["objective"],strict=True)):
        model.minimize(obj);status=solver.solve(model)
        require(status==cp_model.OPTIMAL and solver.value(obj)==want,f"Independent proactive objective level {i} differs ({solver.status_name(status)})")
        model.add(obj==want)


def audit_proactive(s, run, design, cfg, model, wait_model, first_seed, counts, lookup):
    roster.check_metrics(s, run)
    zones,M,pressure=s["zones"],s["move_budget"],pressure_for(s,design)
    clinical_cfg=ClinicalConfig(cost_horizon=48)
    low=loss=0
    occupancy=Counter();group_loss=Counter()
    arrivals=[]
    sample_ticks=set(los.REPLAY_TICKS)
    for flag in ("considered","accepted"):
        sample_ticks.add(next((st["t"] for st in run["trace"] if st["guard"]["proactive"][flag]),None))
    first_defer=next((st["t"] for st in run["trace"] if st["guard"]["proactive"]["deferred_high"]),None)
    for tick,rows,prev,admitted,moves,occupied,regret,step in roster.states(s,run):
        previous.visible_state(s,design,rows,prev,admitted,tick)
        require(all((r["clinical_cdf"],r["score_cdf"])==lookup[s["patients"][r["pid"]]["profile_id"]] for r in rows),"Visible forecast differs")
        arrivals.append(sum(r["arrival"]==tick and r["pid"] not in prev for r in rows))
        chosen,guard,stats=step["assignment"],step["guard"],step["solver_stats"]
        h=guard["proactive"]; clinical,risk=h["clinical"],h["risk"]
        base_guard,base_stats=h["default_guard"],h["default_stats"]
        f=check_assignment(rows,zones,prev,M,chosen);cf=check_assignment(rows,zones,prev,M,clinical)
        require(f==step["f"] and len(chosen)==len(clinical) and f[1]>=cf[1],"Actual occupancy or priority differs")
        baseline=dict(step,assignment=clinical,f=cf,guard=base_guard,solver_stats=base_stats,priority_loss=100*base_guard["raw_loss_score"])
        sample=(s["seed"]==first_seed and tick in sample_ticks) or tick==first_defer
        _,strict,sf,points=roster._physical(s,rows,prev,pressure,baseline,occupied,regret,sample,counts)
        require(base_guard["frontier"]==points and base_guard["n"]==len(clinical)
                and (base_guard["ref_D"],base_guard["ref_R"],base_guard["ref_regret"])==(sf[4],sf[5],points[0]["regret"])
                and base_guard["credit"]==occupied+len(clinical)-100*(regret+base_guard["regret"]),"Clinical strict frontier or credit differs")
        ar=[dict(r) for r in rows]
        los._cost(ar,s,design,clinical_cfg,model,wait_model,prev,admitted,tick,arrivals)
        anchor,detail=roster._waiting(ar,s,design,prev,occupied,regret,low,loss)
        af=check_assignment(ar,zones,prev,M,anchor)
        require(set(clinical)==set(anchor) and af[1]==cf[1] and base_guard["anchor_audit"]==detail
                and sorted(set(anchor)-set(prev))==base_guard["anchor_admissions"]
                and af[4]<=sf[4] and af[5]<=sf[5] and (base_guard["anchor_D"],base_guard["anchor_R"])==(af[4],af[5]),"Clinical anchor differs")
        by_id={r["pid"]:r for r in ar}; groups=_groups(ar)
        n=roster._score_guard(by_id,prev,strict,chosen,low,loss,sf[1]-f[1],counts)
        n0=roster._score_guard(by_id,prev,strict,clinical,low,loss,sf[1]-cf[1],Counter())
        require(n==n0 and (base_guard["raw_loss_score"],base_guard["anchor_score_loss"])==((sf[1]-cf[1])//100,)*2
                and base_guard["n_low_ref"]==n and (base_guard["total_low_admitted"],base_guard["total_score_loss"])==(low+n,loss+(sf[1]-cf[1])//100)
                and loss+(sf[1]-f[1])//100<=base_guard["cumulative_loss_limit"]==(low+n)//4,"Clinical or actual score ledger differs")
        path=base_guard["candidate_path"]
        if clinical==anchor:require(path=="bounded_ordinary_score","Clinical anchor path differs")
        elif path=="anchor_fixed_roster_flow":require(cf[4:6]==af[4:6],"Clinical anchor face differs")
        else:require(path in ("strict_fixed_roster","strict_fixed_roster_flow") and sf[1]==cf[1]
                     and dict(R=cf[5],D=cf[4],regret=base_guard["regret"]) in points,"Clinical strict path differs")
        horizon=min(clinical_cfg.horizon,s["horizon"]-1-tick)
        roster._guard(base_stats,clinical_cfg,clinical!=anchor,horizon)
        require(base_stats["changed_vs_strict"]==(clinical!=strict) and base_stats["budget_changed"]==(base_guard["regret"]!=base_guard["ref_regret"])
                and base_stats["effective_horizon"]==horizon,"Clinical statistics differ")
        if sample:los._replay(s,design,clinical_cfg,model,wait_model,rows,prev,admitted,arrivals,(occupied,regret,low,loss),baseline,counts)
        considered=cf[4]>0 and (cf[5]>0 or bool(clinical.keys()-prev.keys()))
        require(h["considered"]==considered,"Proactive consideration differs")
        costs=_costs(s,ar,by_id.keys(),risk,prev,admitted,tick,moves,groups["high"])
        if considered:_verify_risk(ar,zones,prev,clinical,risk,h["risk_certificate"],pressure,costs,M,cf,sample,counts)
        else:require(risk==clinical and h["risk_certificate"] is None,"Unexpected risk action")
        occupancy.update(g for p in risk for g in groups if p in groups[g])
        limits={g:(cfg.high_budget_bp if g in ("high","protected") else cfg.lower_budget_bp)*occupancy[g]//10000 for g in groups}
        high=min(1,limits["high"]-group_loss["high"],limits["protected"]-group_loss["protected"])
        lower=min(1,limits["lower"]-group_loss["lower"],limits["ordinary"]-group_loss["ordinary"])
        dstar=base_guard["minimum_mismatch"]
        original=min(base_guard["locked_mismatch"],dstar+base_guard["allowance"])
        upper=min(base_guard["locked_mismatch"],dstar+base_guard["cumulative_limit"]-regret,original+int(cfg.mode=="deferral"),cf[4]+1)
        mismatch=min(high,max(0,upper-cf[4])) if cfg.mode=="deferral" else 0
        destination={g:cfg.pressure_scale*v for g,v in previous._dynamic_pressure(rows,s,prev,risk,admitted,tick,arrivals,model,design,pressure).items()}
        require(min(high,lower)>=0 and all(h[k]==v for k,v in dict(occupancy=dict(occupancy),limits=limits,loss_before=dict(group_loss),high_slack=high,
                lower_slack=lower,mismatch_slack=mismatch,high_dest_pressure=destination).items()),"Proactive group credit or dynamic pressure differs")
        counts["dynamic_pressure_checks"]+=1
        if cfg.mode=="placement":high=0
        accepted=False;deltas={};deferred=set()
        if considered:
            alternate=h["alternate"];a=alternate["assignment"]
            base=_values(ar,groups,zones,prev,risk,pressure,costs,destination)
            actual=_values(ar,groups,zones,prev,a,pressure,costs,destination)
            alt_f=check_assignment(ar,zones,prev,M,a)
            pending=by_id.keys()-prev.keys();new=a.keys()-prev.keys();ordinary=pending-groups["protected"]
            low_ref=risk.keys() & ordinary
            cutoff=detail["low_cutoff"]
            if cutoff is None:cutoff=min((by_id[p]["score"] for p in low_ref),default=0)
            lowest=min((by_id[p]["score"] for p in new),default=13)
            preferred={p:r["zone"] for p,r in by_id.items()}
            matched,risk_movers,eligible=_eligibility(ar,zones,prev,risk,groups,costs,high,cfg.release_min)
            clinical_matches={p for p in clinical.keys() & groups["protected"] if zones[clinical[p]]==preferred[p]}
            require(clinical_matches<=matched,"Risk action lost protected clinical match")
            deferred={p for p in matched if zones[a[p]]!=preferred[p]}
            spared={p for p in risk_movers & groups["high"] if a[p]==prev[p]}
            require(len(a)==len(risk) and new & groups["protected"]==(risk.keys()-prev.keys()) & groups["protected"]
                    and len(new & ordinary)==len(low_ref) and all(by_id[p]["score"]>=cutoff-1 for p in new & ordinary)
                    and all(by_id[p]["score"]<=lowest for p in ordinary-new if by_id[p]["wait_steps"]>=6)
                    and all(a[p]==b for p,b in prev.items() if zones[b]==preferred[p])
                    and all(a[p]==b or zones[a[p]]!=zones[b] for p,b in prev.items())
                    and actual["score"]>=base["score"] and actual["waiting_cost"]<=base["waiting_cost"]+cfg.epsilon
                    and actual["D"]<=base["D"]+mismatch and (actual["D"],actual["R"])==(alt_f[4],alt_f[5]),"Alternate admission, incumbent, or mismatch bounds differ")
            require(deferred<=eligible & spared and len(deferred)<=high,"Unauthorized loss of protected match")
            require(all(actual[g+"_moves"]<=base[g+"_moves"] and actual[g+"_matches"]>=base[g+"_matches"]-(lower if g in ("lower","ordinary") else high)
                        for g in groups),"Movement transfer or group matching cap exceeded")
            if deferred or actual["D"]>base["D"]:
                require(actual["R"]<base["R"] and actual["high_moves"]<base["high_moves"] and all(costs[2][p]>=cfg.release_min for p in spared),"Deferral lacked transfer savings or release eligibility")
                counts["release_guards"]+=1
            require(alternate["anchor"]==base and all(alternate[k]==v for k,v in actual.items()) and alternate["status"]=="OPTIMAL"
                    and alternate["solver"] in ("fixed","proactive_cp_sat") and actual["objective"]<=base["objective"],"Reported proactive objective differs")
            if sample:
                _certify(ar,zones,prev,risk,pressure,destination,groups,costs,cfg,cutoff,high,lower,mismatch,base,actual)
                counts["independent_proactive_optima"]+=1
            accepted=actual["objective"]<base["objective"]
            require(accepted or a==risk,"Equal objective did not preserve risk witness")
            if accepted:
                deltas={g:max(0,base[g+"_matches"]-actual[g+"_matches"],len(deferred) if g in ("high","protected") else 0) for g in groups}
            require(chosen==(a if accepted else risk),"Wrong proactive acceptance")
            counts["group_cap_checks"]+=1;counts["protected_identity_checks"]+=1
        else:require(h["alternate"] is None and chosen==risk,"Unconsidered alternate differs")
        group_loss.update(deltas)
        require(all(group_loss[g]<=limits[g] for g in groups) and all(h[k]==v for k,v in dict(accepted=accepted,loss_delta=deltas,
                deferred_high=sorted(deferred),loss_after=dict(group_loss)).items()),"Actual group deferral ledger differs")
        counts["individual_high_deferrals"]+=len(deferred)
        loss+=(sf[1]-f[1])//100;low+=n
        delta=max(0,f[4]-dstar)
        exposure=sum(max(1,by_id[p]["remaining_est_steps"])*(100+pressure.get(zones[b],0)) for p,b in chosen.items() if zones[b]!=by_id[p]["zone"])
        vals=dict(regret=delta,cumulative_regret=regret+delta,credit=occupied+len(chosen)-100*(regret+delta),raw_loss_score=(sf[1]-f[1])//100,
                  total_score_loss=loss,forecast_cost=exposure,candidate_path="proactive" if accepted else "proactive_risk")
        require(0<=delta<=base_guard["allowance"]+int(cfg.mode=="deferral") and regret+delta<=base_guard["cumulative_limit"]==(occupied+len(chosen))//100
                and f[4]<=upper and all(guard[k]==v for k,v in vals.items()) and step["priority_loss"]==sf[1]-f[1],"Final global and score ledgers differ")
        require(all(guard[k]==v for k,v in base_guard.items() if k not in vals)
                and all(stats[k]==v for k,v in base_stats.items() if k!="total_seconds")
                and stats["proactive_considered"]==considered and stats["proactive_accepted"]==accepted,"Final base audit changed")
        counts["decisions"]+=1;counts["group_ledger_checks"]+=1;counts["near_roster_checks"]+=1;counts["accepted_alternates"]+=int(accepted)
        counts["instant_allowance_extensions"]+=int(delta>base_guard["allowance"])
    require((low,loss)==(run["metrics"]["low_admissions"],run["metrics"]["priority_loss_score"]),"Final ordinary ledger differs")
    hs=[st["guard"]["proactive"] for st in run["trace"]];alts=[h["alternate"] for h in hs if h["accepted"]]
    expected=dict(proactive_considered=sum(h["considered"] for h in hs),proactive_accepted=len(alts),
                  roster_changes=sum(h["accepted"] and set(h["alternate"]["assignment"])!=set(h["risk"]) for h in hs),
                  same_state_moves_saved=sum(x["anchor"]["R"]-x["R"] for x in alts),same_state_high_saved=sum(x["anchor"]["high_moves"]-x["high_moves"] for x in alts),
                  same_state_lower_saved=sum(x["anchor"]["lower_moves"]-x["lower_moves"] for x in alts),
                  same_state_high_matches_gained=sum(x["high_matches"]-x["anchor"]["high_matches"] for x in alts),
                  deferred_high=sum(len(h["deferred_high"]) for h in hs),group_match_loss=dict(group_loss))
    expected.update({k+"_steps":sum(st["solver_stats"][k] for st in run["trace"]) for k in ("changed_vs_strict","validation_checked","validation_rejected")})
    require(all(run["metrics"][k]==v for k,v in expected.items()),"Final proactive trace metrics differ")
    counts["trajectories"]+=1


def _authenticate(stage,d,bundle,plan,runner):
    dev=stage=="development"
    require(stage in runner.SPECS and json.loads(json.dumps(plan))==load(OUT/"protocol.json") and plan["design"]==d
            and plan["source_sha256"]==runner.source_hashes() and all(digest(Path(__file__).with_name(k))==v for k,v in plan["source_sha256"].items())
            and plan["controls"]==list(runner.CONTROLS) and plan["rules"]=={n:asdict(c) for n,c in runner.RULES.items()}
            and plan["margins"]==runner.first.MARGINS
            and (plan["high_target"],plan["match_target"],plan["move_ni"],plan["match_ni"],plan["wait_target"])==(.05,.005,1.05,-.005,.01),"Frozen protocol differs")
    for k,file in (("previous_development_sha256","development.json"), ("previous_development_validation_sha256","development_validation.json"),
                   ("previous_development_selection_sha256","selection.json"), ("first_round_protocol_sha256","protocol.json")):
        require(plan[k]==digest(balance.OUT/file),"First development evidence changed")
    initial=load(balance.OUT/"selection.json");initial_audit=load(balance.OUT/"development_validation.json")
    require(initial_audit["status"]=="passed" and initial_audit["result_sha256"]==plan["previous_development_sha256"]
            and initial_audit["selection_sha256"]==plan["previous_development_selection_sha256"]
            and initial_audit["protocol_sha256"]==plan["first_round_protocol_sha256"]
            and initial_audit["selection_recomputed"]==initial and initial_audit["verifier_sha256"]==digest(Path(balance.__file__))
            and not initial["qualified"] and plan["initial_qualified"] is False and plan["initial_selection"]==initial["chosen"]
            and plan["additional_rules"]==list(runner.NEW) and set(initial["candidates"])==set(runner.balance.RULES), "Invalid first-round gate or extension")
    require(not any((balance.OUT/file).exists() for file in ("confirmation.json","confirmation_checkpoint.jsonl","capacity_sensitivity.json","capacity_sensitivity_checkpoint.jsonl")),"Earlier test access detected")
    for k,file in (("protocol","protocol"),("selection","selection"),("result","confirmation"),("validation","confirmation_validation")):
        require(plan[f"previous_{k}_sha256"]==digest(equity.OUT/f"{file}.json"),"Prior evidence changed")
    prior=load(equity.OUT/"confirmation_validation.json")
    require(prior["status"]=="passed" and prior["result_sha256"]==plan["previous_result_sha256"]
            and prior["protocol_sha256"]==plan["previous_protocol_sha256"] and prior["selection_sha256"]==plan["previous_selection_sha256"]
            and load(equity.OUT/"selection.json")["chosen"]==runner.EQUITY,"Prior equity confirmation differs")
    prediction=load(runner.balance.equity.churn.los.PREDICTION)
    require(plan["prediction_selection_sha256"]==digest(runner.balance.equity.churn.los.PREDICTION)
            and prediction["selected"]==bundle.selected and digest(los.OUT/"los_bundle.joblib")==prediction["bundle_sha256"],"LOS bundle differs")
    beds,seeds,layout,levels=runner.SPECS[stage]
    spec=dict(beds=list(beds),seeds=list(seeds),layout=layout,loads=list(levels))
    require(spec==plan["stages"][stage] and len(beds)*len(seeds)*len(levels)=={"development":96,"confirmation":192,"capacity_sensitivity":16}[stage],"Frozen grid differs")
    choice=None;names=list(runner.CONTROLS)
    if dev:names.extend(runner.RULES)
    else:
        # Validate the development report and selection before touching sealed profiles.
        choice=runner.gate()
        v=load(OUT/"development_validation.json")
        require(v["verifier_sha256"]==digest(Path(__file__)) and choice["chosen"] in runner.RULES
                and choice["qualified"]==choice["candidates"][choice["chosen"]]["qualified"],"Development gate differs")
        names.append(choice["chosen"])
    profiles=balance.verify_cohort(stage,plan,choice)
    hashes,lookup=los._grid(profiles,d,bundle,spec)
    manifest=dict(protocol_sha256=digest(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else digest(OUT/"selection.json"),methods=names,scenarios=hashes,
                  archived_controls=plan["previous_development_sha256"] if dev else None)
    result=load(OUT/f"{stage}.json")
    require(result["manifest"]==manifest and result["stage"]==stage and result["methods"]==names,"Proactive manifest differs")
    scenarios={}
    for record in result["scenarios"]:
        sid,s=record["id"],record["scenario"]
        s["zones"]={int(k):v for k,v in s["zones"].items()}
        require(sid not in scenarios and hashes[sid]==record["sha256"]==scenario_digest(s),"Scenario differs from independent reconstruction")
        ids={p["profile_id"] for p in s["patients"].values()}
        require(len(ids)==len(s["patients"]) and ids<=lookup.keys(),"Repeated or unknown profile")
        scenarios[sid]=s
    pairs={(sid,name) for sid in hashes for name in names}
    require(scenarios.keys()==hashes.keys() and len(result["runs"])==len(pairs)
            and {(r["scenario"],r["method"]) for r in result["runs"]}==pairs,"Incomplete paired grid")
    archived={}
    if dev:
        old=load(balance.OUT/"development.json")
        old_names=set(runner.CONTROLS) | set(runner.balance.RULES)
        require(old["manifest"]["scenarios"]==hashes and set(old["methods"])==old_names,"Archived first development grid differs")
        archived={(r["scenario"],r["method"]):r for r in old["runs"]}
        require(len(archived)==len(old["runs"])==len(hashes)*len(old_names)
                and archived.keys()=={(sid,n) for sid in hashes for n in old_names},"Missing archived first-round traces")
    return result,scenarios,lookup,archived,choice


def _audit_run(s,r,d,runner,model,wait,first_seed,counts,lookup,archived):
    name=r["method"]
    if (r["scenario"],name) in archived:
        require(r==archived[r["scenario"],name],"Archived first-round trajectory differs")
        roster.check_metrics(s,r);counts["trajectories"]+=1;counts["decisions"]+=len(r["trace"]);counts["archived_first_round_recomputed"]+=1
    elif name not in runner.NEW:
        balance._audit_run(s,r,d,runner.balance,model,wait,first_seed,counts,lookup,{})
        return
    else:audit_proactive(s,r,d,runner.NEW[name],model,wait,first_seed,counts,lookup)
    metrics=equity.independent_group_metrics(s,r)
    require(metrics==r["group_metrics"] and metrics["current_high_moves"]==r["metrics"]["high_score_moves"]
            and metrics["current_high_moves"]+metrics["current_lower_moves"]==r["metrics"]["moves"]
            and metrics["protected_moves"]+metrics["unprotected_moves"]==r["metrics"]["moves"],"Realized group metrics differ")
    counts["group_metrics_recomputed"]+=1


def _initialize_auditor():
    global _model,_wait
    _model=roster.load_training_forecast_v2()
    _wait=load(roster.FIFTH.parent/"protocol.json")["forecast"]


def _audit_scenario(job):
    import run_proactive_refinement as runner
    stage,sid,s,runs,d,first_seed,lookup,archived=job
    counts={}
    for run in runs:
        name=run["method"];counts[name]=Counter()
        try:_audit_run(s,run,d,runner,_model,_wait,first_seed,counts[name],lookup,archived)
        except Exception as exc:raise AssertionError(f"{stage} / {sid} / {name}: {exc}") from exc
    return counts


def _audit_grid(stage,result,scenarios,d,lookup,archived,start):
    workers=min(6,max(1,int(os.environ.get("PROACTIVE_AUDIT_WORKERS","6"))))
    counters={n:Counter() for n in result["methods"]};first_seed=min(s["seed"] for s in scenarios.values())
    grouped={sid:[] for sid in scenarios}
    for run in result["runs"]:grouped[run["scenario"]].append(run)
    def jobs():
        for sid,s in scenarios.items():
            local={p["profile_id"]:lookup[p["profile_id"]] for p in s["patients"].values()}
            controls={(sid,n):archived[sid,n] for n in counters if (sid,n) in archived}
            yield stage,sid,s,grouped[sid],d,first_seed,local,controls
    def collect(results):
        for i,counts in enumerate(results,1):
            require(counts.keys()==counters.keys(),"Incomplete scenario audit")
            for name,stats in counts.items():counters[name].update(stats)
            if i%8==0:print("Verified",stage,i,"/",len(scenarios),"scenarios",round(perf_counter()-start,1),"s",flush=True)
    if workers==1:_initialize_auditor();collect(map(_audit_scenario,jobs()))
    else:
        with ProcessPoolExecutor(max_workers=workers,initializer=_initialize_auditor) as pool:collect(pool.map(_audit_scenario,jobs()))
    return counters


def audit_stage(stage,d,bundle,plan):
    import run_proactive_refinement as runner
    start=perf_counter()
    result,scenarios,lookup,archived,choice=_authenticate(stage,d,bundle,plan,runner)
    counters=_audit_grid(stage,result,scenarios,d,lookup,archived,start)
    require(equity._summary(result["runs"])==result["summary"] and equity._group_summary(result["runs"])==result["group_summary"],"Independent summaries differ")
    decisions=sum(s["horizon"] for s in scenarios.values())
    for name,c in counters.items():
        require(c["trajectories"]==c["group_metrics_recomputed"]==len(scenarios) and c["decisions"]==decisions,"Incomplete verification")
        if name in runner.NEW:
            require(c["group_ledger_checks"]==c["near_roster_checks"]==c["dynamic_pressure_checks"]==decisions
                    and c["independent_proactive_optima"]>0 and c["independent_risk_optima"]>0 and c["decision_replays"]>0,"Incomplete proactive checks")
        elif stage=="development":
            require(c["archived_first_round_recomputed"]==len(scenarios),"First-round trace audit incomplete")
        elif name in runner.balance.RULES:
            require(c["group_ledger_checks"]==c["near_roster_checks"]==decisions and c["independent_balanced_optima"]>0
                    and c["independent_risk_optima"]>0 and c["decision_replays"]>0,"Incomplete formal first-round candidate audit")
    manifest=result["manifest"];total=sum(counters.values(),Counter())
    report=dict(status="passed",stage=stage,scenarios=len(scenarios),profiles_available=len(lookup),by_method=counters,**total,
                protocol_sha256=manifest["protocol_sha256"],selection_sha256=manifest["selection_sha256"],verifier_sha256=digest(Path(__file__)),
                result_sha256=digest(OUT/f"{stage}.json"),cohort_audit_sha256=digest(balance.OUT/"cohort_audit.json"))
    if stage=="development":
        choice=balance.independent_selection(result,scenarios,runner);require(choice==runner.select(result,scenarios),"Independent selection differs")
        report["selection_recomputed"]=choice
    else:
        stats=balance.independent_statistics(result,scenarios,choice["chosen"],runner)
        require(stats==runner.analyze(result,scenarios,choice["chosen"]),"Independent formal statistics differ")
        report["acceptance_recomputed"]=stats["acceptance"]
        report["primary_pairs_recomputed"]={label:{ref:{**{k:t["comparisons"][ref][k] for k in (los.WAIT,los.MOVE)},
                    **{k:t["group_comparisons"][ref][k] for k in GROUP_KEYS if k.endswith("_rate")}} for ref in runner.CONTROLS} for label,t in stats["scopes"].items()}
    report["audit_seconds"]=perf_counter()-start
    print("Verified",stage,len(scenarios),"scenarios",dict(total),flush=True)
    return result,scenarios,report
