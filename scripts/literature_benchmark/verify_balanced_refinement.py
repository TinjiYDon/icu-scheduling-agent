"""Independent audit of balanced movement guards, cohort seals and paired endpoints."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from math import prod
from pathlib import Path
from time import perf_counter
import json
import os
import zipfile

import numpy as np
from ortools.sat.python import cp_model

import prepare_los_cohorts as cohorts
import verify_equity_refinement as equity
import verify_churn_refinement as previous
import verify_clinical_los_schedule as los
import verify_multistage_roster as roster
from clinical_los_policy import ClinicalConfig
from evaluation import check_assignment, scenario_digest
from run_waiting_optimization import PAIR_METRICS
from run_stability_benchmark import pressure_for
from verify_experiment import require

OUT = cohorts.base.ROOT / "output/icu_balanced_refinement"
DEV, TEST = equity.TEST, OUT / "sealed_test_profiles.json"
GROUPS, GROUP_KEYS = equity.GROUPS, equity.GROUP_KEYS
load, digest = equity.load, equity.digest


def verify_cohort(stage, plan, selected):
    audit = load(OUT / "cohort_audit.json")
    prior = load(equity.OUT / "cohort_audit.json")
    sha = digest(OUT / "cohort_audit.json")
    require((OUT / "cohort_audit.sha256").read_text().split() == [sha, "cohort_audit.json"], "Audit seal differs")
    require(audit["schema_version"] == 1 and audit["prior_equity_audit_sha256"] == digest(equity.OUT / "cohort_audit.json")
            and audit["prior_equity_files"] == prior["files"]
            and all(audit[k] == prior[k] for k in ("prior_churn_audit_sha256", "prior_churn_files", "prior_los_audit_sha256",
                                                   "prior_los_files", "prior_groups", "source_archive", "source_members", "exclusions",
                                                   "clinical_hours", "selection", "lab_items", "vital_items", "feature_cutoff",
                                                   "duration_label", "clinical_scores")), "Previous chain or source changed")
    require(all(audit[k] is True for k in ("exact_tenth_reconstruction", "exact_ninth_reconstruction_verified_from_prior_audit",
                                          "exact_eighth_reconstruction_verified_from_prior_audit", "prior_first_seven_cohort_hash_chain_verified",
                                          "disjoint_subjects", "original_exclusions_applied", "uses_no_post_h24_predictors"))
            and audit["tenth_profiles_reconstructed"] == prior["complete"], "Reconstruction chain differs")
    require((audit["candidate_rank_start"], audit["candidate_rank_end"], audit["candidate_count"]) == (29501, 32500, 3000)
            and prior["candidate_rank_end"] + 1 == audit["candidate_rank_start"]
            and audit["complete"] + audit["incomplete"] == 3000 and audit["profile_id_prefix"] == "BA"
            and audit["selection_counts"]["candidate_distinct_subjects"] == 32500
            and audit["lab_scan"]["stopped_at_prefix_boundary"] and audit["vital_scan"]["stopped_at_prefix_boundary"], "Eleventh frame differs")
    require(plan["cohort_audit_sha256"] == sha and plan["development_cohort_sha256"] == digest(DEV)
            and plan["sealed_test_sha256"] == audit["files"][TEST.stem]["sha256"], "Frozen case fingerprint differs")
    tenth_plan = load(equity.OUT / "protocol.json")
    previous_profiles = equity.verify_cohort("development", tenth_plan, None)
    keys = sorted(previous_profiles[0]["features"])
    require(prior["files"][DEV.stem]["sha256"] == digest(DEV), "Tenth profile hash differs")
    dev = equity._profiles(DEV, prior, keys, "EQ")
    if stage == "development":
        return dev
    require(selected is not None, "Eleventh access requires independent selection")
    require(digest(TEST) == plan["sealed_test_sha256"], "Sealed eleventh cohort changed")
    with zipfile.ZipFile(cohorts.base.ARCHIVE) as archive:
        for item in audit["source_members"].values():
            info = archive.getinfo(item["member"])
            require(info.CRC == item["zip_crc32"] and info.file_size == item["zipped_member_uncompressed_bytes"], "Source fingerprint differs")
        excluded, exclusion_meta = cohorts.base.excluded_subjects()
        require(len(excluded) == 202 and exclusion_meta == audit["exclusions"], "Original exclusions differ")
        stats = Counter()
        stays = cohorts.base.choose_stays(archive, archive.getinfo(audit["source_members"]["icustays"]["member"]), excluded, 32500, stats)
        subjects = list(stays)
        require(len(subjects) == len(set(subjects)) == 32500 and subjects == sorted(subjects)
                and not set(subjects) & excluded and dict(stats) == audit["selection_counts"], "Raw candidate frame differs")
    return equity._profiles(TEST, audit, keys, "BA")


def _groups(rows):
    high = {r["pid"] for r in rows if r["score"] >= 4}
    protected = {r["pid"] for r in rows if max(r["score"], r["initial_score"]) >= 4}
    ids = {r["pid"] for r in rows}
    return dict(high=high, protected=protected, lower=ids-high, ordinary=ids-protected)


def _costs(s, rows, candidates, risk, prev, admitted, tick, moves, high):
    burden, disruption, release, opportunity = {}, {}, {}, {}
    by_id = {r["pid"]: r for r in rows}
    for p in candidates:
        age = tick-admitted[p] if p in prev else 0
        cdf = np.interp(age+np.arange(12), s["los_knots"], by_id[p]["clinical_cdf"])
        curve = np.clip((cdf-cdf[0])/(1-cdf[0]), 0., 1.) if cdf[0] < 1 else np.r_[0., np.ones(11)]
        burden[p] = round(100*float(np.sum(1-curve)))
        release[p] = float(curve[6])
        disruption[p] = 10000*(min(3,moves[p])+int(age<=3))
    caps = Counter(s["zones"].values())
    for p in candidates:
        g = by_id[p]["zone"]
        occupants = sorted(q for q,b in risk.items() if s["zones"][b] == g)
        vacancy = 0. if not caps[g] else 1. if len(occupants)<caps[g] else 1.-prod(1.-release[q] for q in occupants if q!=p)
        opportunity[p] = round(100000*(1.-release[p])*vacancy)+100000*int(p in high and p not in prev)
    return burden, disruption, release, opportunity


def _values(rows, groups, zones, prev, assignment, pressure, costs, mode):
    by_id = {r["pid"]:r for r in rows}
    new = assignment.keys()-prev.keys()
    moved = {p for p,b in prev.items() if assignment[p]!=b}
    matched = {p for p,b in assignment.items() if zones[b]==by_id[p]["zone"]}
    missing = assignment.keys()-matched
    burden, disruption, _, opportunity = costs
    exposure = sum(burden[p]*(100+pressure.get(zones[assignment[p]],0)) for p in missing)+sum(disruption[p] for p in moved)
    future = exposure+sum(opportunity[p] for p in missing)
    waiting = sum(by_id[p]["waiting_cost"] for p in new)
    score = sum(by_id[p]["score"] for p in new)
    counts = {k+"_moves":len(moved & g) for k,g in groups.items()}
    counts.update({k+"_matches":len(matched & g) for k,g in groups.items()})
    objective = [len(moved),len(missing),-counts["high_matches"],-counts["protected_matches"],exposure if mode=="risk" else future,waiting,-score]
    return dict(R=len(moved),D=len(missing),exposure=exposure,future_cost=future,waiting_cost=waiting,score=score,objective=objective,**counts)


def _locks(rows,zones,prev,clinical,groups):
    pref = {r["pid"]:r["zone"] for r in rows}
    return {p:pref[p] for p,b in clinical.items() if (p in prev and zones[prev[p]]==pref[p])
            or (p in groups["protected"] and zones[b]==pref[p])}


def _verify_risk(rows,zones,prev,clinical,risk,cert,pressure,costs,M,physical,sample,counts):
    groups=_groups(rows); pref={r["pid"]:r["zone"] for r in rows}
    alt=cert["candidate"]; other=alt["assignment"]
    locks=_locks(rows,zones,prev,clinical,groups)
    for a in (other,risk):
        f=check_assignment(rows,zones,prev,M,a)
        require(a.keys()==clinical.keys() and f[4:6]==physical[4:6]
                and all(zones[a[p]]==g for p,g in locks.items())
                and all(a[p]==b or zones[a[p]]!=zones[b] for p,b in prev.items()),"Risk same-state physical bounds differ")
    burden,disruption,_,_=costs
    exposure=lambda a:sum(burden[p]*(100+pressure.get(zones[b],0)) for p,b in a.items() if pref[p]!=zones[b])+sum(disruption[p] for p,b in prev.items() if a[p]!=b)
    cv,av=exposure(clinical),exposure(other)
    require(cert["clinical_exposure"]==cv and alt["exposure"]==av and av<=cv and (alt["R"],alt["D"])==(physical[5],physical[4])
            and alt["solver"] in ("fixed","flow_rd","flow_dr","bounded","exact_face")
            and cert["accepted"]==(av<cv) and risk==(other if av<cv else clinical),"Risk exact-face exposure or acceptance differs")
    if sample:
        model=cp_model.CpModel(); caps=Counter(zones.values())
        x={(p,g):model.new_bool_var("") for p in clinical for g in caps}
        for p in clinical:model.add_exactly_one(x[p,g] for g in caps)
        for g,c in caps.items():model.add(sum(x[p,g] for p in clinical)<=c)
        for p,g in locks.items():model.add(x[p,g]==1)
        r=sum(1-x[p,zones[b]] for p,b in prev.items()); d=len(clinical)-sum(x.get((p,pref[p]),0) for p in clinical)
        model.add(r==physical[5]);model.add(d==physical[4])
        obj=sum((burden[p]*(100+pressure.get(g,0))*int(pref[p]!=g)+disruption[p]*int(p in prev and zones[prev[p]]!=g))*v for (p,g),v in x.items())
        model.minimize(obj); solver=cp_model.CpSolver();solver.parameters.num_search_workers=1;solver.parameters.max_time_in_seconds=20
        status=solver.solve(model)
        require(status==cp_model.OPTIMAL and solver.value(obj)==av,"Risk face independently proved optimum differs")
        counts["independent_risk_optima"]+=1


def _certify(rows,zones,prev,clinical,risk,pressure,groups,costs,cfg,cutoff,slack,mismatch,base,actual):
    """Unreduced ward-domain model. Each lexicographic level is certified separately."""
    by_id={r["pid"]:r for r in rows};pref={p:r["zone"] for p,r in by_id.items()}
    pending=by_id.keys()-prev.keys();severe=(risk.keys()-prev.keys()) & groups["protected"]
    ordinary=pending-groups["protected"]; new_low=risk.keys() & ordinary
    options={p for p in ordinary if by_id[p]["score"]>=cutoff-1}
    required=prev.keys() | severe; domain=required | options
    model=cp_model.CpModel();caps=Counter(zones.values())
    x={(p,g):model.new_bool_var("") for p in sorted(domain) for g in caps}
    selected={p:sum(x[p,g] for g in caps) for p in domain}
    for p in domain:model.add(selected[p]==1 if p in required else selected[p]<=1)
    for g,n in caps.items():model.add(sum(x[p,g] for p in domain)<=n)
    for p,g in _locks(rows,zones,prev,clinical,groups).items():model.add(x[p,g]==1)
    model.add(sum(selected[p] for p in options)==len(new_low))
    new=domain-prev.keys();price=sum(by_id[p]["waiting_cost"]*selected[p] for p in new)
    score=sum(by_id[p]["score"]*selected[p] for p in new)
    model.add(price<=base["waiting_cost"]+cfg.epsilon);model.add(score>=base["score"])
    for p in ordinary:
        if by_id[p]["wait_steps"]>=6:
            for q in new:
                if by_id[q]["score"]<by_id[p]["score"]:model.add(selected[q]<=selected.get(p,0))
    moved={p:1-x[p,zones[b]] for p,b in prev.items()}; matched={p:x.get((p,pref[p]),0) for p in domain}
    r=sum(moved.values());d=len(risk)-sum(matched.values());ms={}
    for key, group in groups.items():
        model.add(sum(v for p,v in moved.items() if p in group)<=base[key+"_moves"])
        ms[key]=sum(v for p,v in matched.items() if p in group)
        model.add(ms[key]>=base[key+"_matches"]-(slack if key in ("lower","ordinary") else 0))
    burden,disruption,release,opportunity=costs
    if mismatch and slack and base["R"]:
        extra=model.new_bool_var("");model.add(d<=base["D"]+mismatch*extra);model.add(r<=base["R"]-extra)
        for p,b in prev.items():
            if risk[p]!=b and release[p]<cfg.release_min:model.add(moved[p]>=extra)
    else:model.add(d<=base["D"])
    cost=sum(((burden[p]*(100+pressure.get(g,0))+(opportunity[p] if cfg.cost_mode=="future" else 0))*int(g!=pref[p])
              +disruption[p]*int(p in prev and g!=zones[prev[p]]))*v for (p,g),v in x.items())
    goals=(r,d,-ms["high"],-ms["protected"],cost,price,-score)
    solver=cp_model.CpSolver();solver.parameters.num_search_workers=1;solver.parameters.max_time_in_seconds=20
    for i,(obj,want) in enumerate(zip(goals,actual["objective"],strict=True)):
        model.minimize(obj);status=solver.solve(model)
        require(status==cp_model.OPTIMAL and solver.value(obj)==want,f"Independent balanced objective level {i} differs ({solver.status_name(status)})")
        model.add(obj==want)


def _forecast_pass(base, alt):
    e=1e-8
    require(set(base)==set(alt) and all(np.isfinite(v) for d in (base,alt) for v in d.values()), "Malformed forecast values")
    require(all(0<=d[g+"_matching_rate"]<=1 for d in (base,alt) for g in ("high","lower","protected","ordinary")), "Malformed forecast matching rate")
    safe=all(alt[k]<=base[k]+e for k in ("queue_value","moves","initial_high_wait","current_high_wait"))
    safe &= alt["mismatch_rate"]<=base["mismatch_rate"]+.0025+e and alt["new_admissions"]>=base["new_admissions"]-e
    for g in ("high","lower","protected","ordinary"):
        safe &= alt[g+"_moves"]<=base[g+"_moves"]+e and alt[g+"_matching_rate"]>=base[g+"_matching_rate"]-(.005 if g in ("lower","ordinary") else 0)-e
    improved=alt["moves"]<base["moves"]-e or alt["high_matching_rate"]>base["high_matching_rate"]+e or alt["mismatch_rate"]<base["mismatch_rate"]-e
    return safe and improved


def _forecast_paths(rows,s,prev,admitted,tick,arrivals,horizon,count,seed,model):
    from multistage_forecast_v2 import sample_paths
    paths=sample_paths(rows,prev,admitted,tick,arrivals,horizon,count,seed,model,beds=len(s["zones"]))
    rng=np.random.default_rng(seed);grid=np.arange(s["los_knots"][-1]+1)
    for row in sorted(rows,key=lambda r:(r["rank"],r["pid"])):
        p=row["pid"];age=tick-admitted[p] if p in prev else 0
        cdf=np.interp(grid,s["los_knots"],row["clinical_cdf"])
        u=rng.random(count)
        if count>1:u=(rng.permutation(count)+u)/count
        for world,duration in zip(paths,np.searchsorted(cdf,cdf[age]+(1-cdf[age])*u,side="right")):
            world["patients"][p]["service_steps"]=int(duration)
    return paths


def _audit_forecast(h,cfg,proposed,s,rows,prev,admitted,tick,arrivals,model,wait_model,design,pressure,regret,low,loss,sample,counts):
    horizon=min(3,59-tick) if proposed and cfg.confirm and tick<59 else 0
    require(h["forecast_horizon"]==horizon,"Forecast guard eligibility differs")
    if not horizon:
        require(h["forecast_plan"] is h["forecast_validation"] is None and h["forecast_rejected"] is False,"Unexpected forecast rejection or draws")
        return proposed
    counts["forecast_plan_checks"]+=1
    plan,validation=h["forecast_plan"],h["forecast_validation"]
    require(isinstance(plan,list) and len(plan)==2,"Required four-draw forecast comparison missing")
    passed=_forecast_pass(*plan)
    require((validation is not None)==passed,"Independent six-draw validation eligibility differs")
    if passed:
        require(isinstance(validation,list) and len(validation)==2,"Required six-draw forecast comparison missing")
        counts["forecast_validation_checks"]+=1
        accepted=_forecast_pass(*validation)
    else:accepted=False
    require(h["forecast_rejected"]== (not accepted),"Forecast rejection differs")
    counts["forecast_rejections"]+=int(not accepted)
    if sample:
        from balanced_refinement_policy import forecast_balance
        seed=(s["seed"]*1000003+tick*9176+479+82347391)%2**32
        batches=[(4,seed,plan)]
        if passed:batches.append((6,(seed+1357913579)%2**32,validation))
        for count,key,expected in batches:
            paths=_forecast_paths(rows,s,prev,admitted,tick,arrivals,horizon,count,key,model)
            values=[forecast_balance(a,rows,s["zones"],prev,s["move_budget"],admitted,tick,arrivals,paths,h["default_guard"],regret,low,loss,pressure,design,wait_model)
                    for a in (h["risk"],h["alternate"]["assignment"])]
            require(values==expected,"Independent conditional forecast replay differs")
            counts["forecast_replays"]+=1
    return accepted


def audit_balanced(s, run, design, cfg, model, wait_model, first_seed, counts, lookup):
    roster.check_metrics(s, run)
    zones,M,pressure=s["zones"],s["move_budget"],pressure_for(s,design)
    clinical_cfg=ClinicalConfig(cost_horizon=48)
    low=loss=lower_n=union_n=lower_loss=union_loss=0
    arrivals=[]
    sample_ticks=set(los.REPLAY_TICKS)
    for flag in ("considered","accepted"):
        sample_ticks.add(next((st["t"] for st in run["trace"] if st["guard"]["balanced"][flag]),None))
    sample_ticks.add(next((st["t"] for st in run["trace"] if st["guard"]["balanced"]["forecast_plan"] is not None),None))
    sample_ticks.add(next((st["t"] for st in run["trace"] if st["guard"]["balanced"]["forecast_rejected"]),None))
    for tick,rows,prev,admitted,moves,occupied,regret,step in roster.states(s,run):
        previous.visible_state(s,design,rows,prev,admitted,tick)
        require(all((r["clinical_cdf"],r["score_cdf"])==lookup[s["patients"][r["pid"]]["profile_id"]] for r in rows),"Visible forecast differs")
        arrivals.append(sum(r["arrival"]==tick and r["pid"] not in prev for r in rows))
        chosen,guard,stats=step["assignment"],step["guard"],step["solver_stats"]
        h=guard["balanced"]; clinical,risk=h["clinical"],h["risk"]
        base_guard,base_stats=h["default_guard"],h["default_stats"]
        f=check_assignment(rows,zones,prev,M,chosen);cf=check_assignment(rows,zones,prev,M,clinical)
        require(f==step["f"] and len(chosen)==len(clinical) and f[1]>=cf[1],"Actual occupancy or priority differs")
        baseline=dict(step,assignment=clinical,f=cf,guard=base_guard,solver_stats=base_stats,priority_loss=100*base_guard["raw_loss_score"])
        sample=s["seed"]==first_seed and tick in sample_ticks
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
        require(h["considered"]==considered,"Balanced consideration differs")
        costs=_costs(s,ar,by_id.keys(),risk,prev,admitted,tick,moves,groups["high"])
        if considered:_verify_risk(ar,zones,prev,clinical,risk,h["risk_certificate"],pressure,costs,M,cf,sample,counts)
        else:require(risk==clinical and h["risk_certificate"] is None,"Unexpected risk action")
        lower_n+=len(risk.keys() & groups["lower"]);union_n+=len(risk.keys() & groups["ordinary"])
        ll,ul=cfg.deferral_bp*lower_n//10000,cfg.deferral_bp*union_n//10000
        slack=min(1,ll-lower_loss,ul-union_loss)
        dstar=base_guard["minimum_mismatch"]
        allowed=min(base_guard["locked_mismatch"],dstar+base_guard["allowance"],dstar+base_guard["cumulative_limit"]-regret)
        mismatch=min(slack,max(0,allowed-cf[4]))
        require(slack>=0 and all(h[k]==v for k,v in dict(lower_occupied=lower_n,unprotected_occupied=union_n,lower_limit=ll,unprotected_limit=ul,
                lower_loss_before=lower_loss,unprotected_loss_before=union_loss,lower_slack=slack,mismatch_slack=mismatch).items()),"Group matching deferral ledger differs")
        accepted=False;ld=ud=0
        if considered:
            alternate=h["alternate"];a=alternate["assignment"]
            base=_values(ar,groups,zones,prev,risk,pressure,costs,cfg.cost_mode)
            actual=_values(ar,groups,zones,prev,a,pressure,costs,cfg.cost_mode)
            alt_f=check_assignment(ar,zones,prev,M,a)
            pending=by_id.keys()-prev.keys();new=a.keys()-prev.keys(); ordinary=pending-groups["protected"]
            low_ref=risk.keys() & ordinary
            cutoff=detail["low_cutoff"]
            if cutoff is None:cutoff=min((by_id[p]["score"] for p in low_ref),default=0)
            lowest=min((by_id[p]["score"] for p in new),default=13)
            locks=_locks(ar,zones,prev,clinical,groups)
            require(len(a)==len(risk) and new & groups["protected"]==(risk.keys()-prev.keys()) & groups["protected"]
                    and len(new & ordinary)==len(low_ref) and all(by_id[p]["score"]>=cutoff-1 for p in new & ordinary)
                    and all(by_id[p]["score"]<=lowest for p in ordinary-new if by_id[p]["wait_steps"]>=6)
                    and all(zones[a[p]]==g for p,g in locks.items())
                    and all(a[p]==b or zones[a[p]]!=zones[b] for p,b in prev.items())
                    and actual["score"]>=base["score"] and actual["waiting_cost"]<=base["waiting_cost"]+cfg.epsilon
                    and actual["D"]<=base["D"]+mismatch and (actual["D"],actual["R"])==(alt_f[4],alt_f[5]),"Alternate admission, lock, or global bounds differ")
            require(all(actual[g+"_moves"]<=base[g+"_moves"] and actual[g+"_matches"]>=base[g+"_matches"]-(slack if g in ("lower","ordinary") else 0)
                        for g in groups),"Alternate movement transfer or matching cap exceeded")
            spared={p for p,b in prev.items() if risk[p]!=b and a[p]==b}
            if actual["D"]>base["D"]:require(actual["R"]<base["R"] and all(costs[2][p]>=cfg.release_min for p in spared),"Deferral failed release criterion")
            require(alternate["anchor"]==base and all(alternate[k]==v for k,v in actual.items()) and alternate["status"]=="OPTIMAL"
                    and alternate["solver"] in ("fixed","balanced_cp_sat") and actual["objective"]<=base["objective"],"Reported integer alternate objective differs")
            if sample:
                _certify(ar,zones,prev,clinical,risk,pressure,groups,costs,cfg,cutoff,slack,mismatch,base,actual)
                counts["independent_balanced_optima"]+=1
            proposed=actual["objective"]<base["objective"]
            require(proposed or a==risk,"Equal objective did not preserve risk witness")
            accepted=_audit_forecast(h,cfg,proposed,s,rows,prev,admitted,tick,arrivals,model,wait_model,design,pressure,regret,low,loss,sample,counts)
            if accepted:
                ld=max(0,base["lower_matches"]-actual["lower_matches"]);ud=max(0,base["ordinary_matches"]-actual["ordinary_matches"])
            require(chosen==(a if accepted else risk),"Wrong balanced acceptance")
            counts["group_cap_checks"]+=1;counts["protected_identity_checks"]+=1
        else:
            require(h["alternate"] is None and chosen==risk,"Unconsidered alternate differs")
            _audit_forecast(h,cfg,False,s,rows,prev,admitted,tick,arrivals,model,wait_model,design,pressure,regret,low,loss,sample,counts)
        lower_loss+=ld;union_loss+=ud
        require(lower_loss<=ll and union_loss<=ul and all(h[k]==v for k,v in dict(accepted=accepted,lower_loss_delta=ld,unprotected_loss_delta=ud,
                lower_loss_after=lower_loss,unprotected_loss_after=union_loss).items()),"Actual group ledger differs")
        loss+=(sf[1]-f[1])//100;low+=n
        delta=max(0,f[4]-dstar)
        exposure=sum(max(1,by_id[p]["remaining_est_steps"])*(100+pressure.get(zones[b],0)) for p,b in chosen.items() if zones[b]!=by_id[p]["zone"])
        vals=dict(regret=delta,cumulative_regret=regret+delta,credit=occupied+len(chosen)-100*(regret+delta),raw_loss_score=(sf[1]-f[1])//100,
                  total_score_loss=loss,forecast_cost=exposure,candidate_path="balanced" if accepted else "balanced_risk")
        require(0<=delta<=base_guard["allowance"] and regret+delta<=base_guard["cumulative_limit"] and f[4]<=base_guard["locked_mismatch"]
                and all(guard[k]==v for k,v in vals.items()) and step["priority_loss"]==sf[1]-f[1],"Final global ledger differs")
        require(all(guard[k]==v for k,v in base_guard.items() if k not in vals)
                and all(stats[k]==v for k,v in base_stats.items() if k!="total_seconds")
                and stats["balanced_considered"]==considered and stats["balanced_accepted"]==accepted,"Final base audit changed")
        counts["decisions"]+=1;counts["group_ledger_checks"]+=1;counts["near_roster_checks"]+=1;counts["accepted_alternates"]+=int(accepted)
    require((low,loss)==(run["metrics"]["low_admissions"],run["metrics"]["priority_loss_score"]),"Final ordinary ledger differs")
    hs=[st["guard"]["balanced"] for st in run["trace"]];alts=[h["alternate"] for h in hs if h["accepted"]]
    expected=dict(balanced_considered=sum(h["considered"] for h in hs),balanced_accepted=len(alts),
                  roster_changes=sum(h["accepted"] and set(h["alternate"]["assignment"])!=set(h["risk"]) for h in hs),
                  same_state_moves_saved=sum(x["anchor"]["R"]-x["R"] for x in alts),same_state_high_saved=sum(x["anchor"]["high_moves"]-x["high_moves"] for x in alts),
                  same_state_lower_saved=sum(x["anchor"]["lower_moves"]-x["lower_moves"] for x in alts),
                  same_state_high_matches_gained=sum(x["high_matches"]-x["anchor"]["high_matches"] for x in alts),
                  lower_match_loss=lower_loss,unprotected_match_loss=union_loss)
    expected.update({k+"_steps":sum(st["solver_stats"][k] for st in run["trace"]) for k in ("changed_vs_strict","validation_checked","validation_rejected")})
    require(all(run["metrics"][k]==v for k,v in expected.items()),"Final balanced metrics differ")
    counts["trajectories"]+=1


def _authenticate(stage,d,bundle,plan,runner):
    dev=stage=="development"
    require(stage in runner.SPECS and json.loads(json.dumps(plan))==load(OUT/"protocol.json") and plan["design"]==d
            and plan["source_sha256"]==runner.source_hashes() and all(digest(Path(__file__).with_name(k))==v for k,v in plan["source_sha256"].items())
            and plan["controls"]==list(runner.CONTROLS) and plan["rules"]=={n:asdict(c) for n,c in runner.RULES.items()}
            and plan["margins"]==runner.first.MARGINS
            and (plan["high_target"],plan["match_target"],plan["move_ni"],plan["match_ni"],plan["wait_target"])==(.05,.005,1.05,-.005,.01),"Frozen protocol differs")
    for k,file in (("protocol","protocol"),("selection","selection"),("result","confirmation"),("validation","confirmation_validation")):
        require(plan[f"previous_{k}_sha256"]==digest(equity.OUT/f"{file}.json"),"Prior evidence changed")
    prior=load(equity.OUT/"confirmation_validation.json")
    require(prior["status"]=="passed" and prior["result_sha256"]==plan["previous_result_sha256"]
            and prior["protocol_sha256"]==plan["previous_protocol_sha256"] and prior["selection_sha256"]==plan["previous_selection_sha256"]
            and load(equity.OUT/"selection.json")["chosen"]==runner.EQUITY,"Prior equity confirmation differs")
    prediction=load(runner.equity.churn.los.PREDICTION)
    require(plan["prediction_selection_sha256"]==digest(runner.equity.churn.los.PREDICTION)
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
    profiles=verify_cohort(stage,plan,choice)
    hashes,lookup=los._grid(profiles,d,bundle,spec)
    manifest=dict(protocol_sha256=digest(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else digest(OUT/"selection.json"),methods=names,scenarios=hashes,
                  archived_controls=plan["previous_result_sha256"] if dev else None)
    result=load(OUT/f"{stage}.json")
    require(result["manifest"]==manifest and result["stage"]==stage and result["methods"]==names,"Balanced manifest differs")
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
        old=load(equity.OUT/"confirmation.json")
        require(all(old["manifest"]["scenarios"].get(sid)==sha for sid,sha in hashes.items()),"Tenth archived scenario differs")
        archived={(r["scenario"],r["method"]):r for r in old["runs"] if r["scenario"] in hashes and r["method"] in runner.CONTROLS}
        require(len(archived)==len(hashes)*len(runner.CONTROLS),"Missing archived controls")
    return result,scenarios,lookup,archived,choice


def independent_selection(result,scenarios,runner):
    scopes=equity._scopes(result,scenarios)
    tables={k:equity._summary(rows) for k,rows in scopes.items()}; groups={k:equity._group_summary(rows) for k,rows in scopes.items()}
    seeds=sorted({s["seed"] for s in scenarios.values()});require(len(seeds)==12,"Development seed count differs")
    halves=[equity._group_summary([r for r in scopes["surge"] if scenarios[r["scenario"]]["seed"] in part]) for part in (seeds[:6],seeds[6:])]
    clinical,risk,prior_eq=runner.CLINICAL,runner.RISK,runner.EQUITY
    su,sg=tables["surge"],groups["surge"]
    hm,lm,match="current_high_move_rate","current_lower_move_rate","current_high_matching_rate"
    candidates={}
    for name in runner.RULES:
        checks={ref:{label:los._quality(t[name],t[ref]) for label,t in tables.items()} for ref in (clinical,risk,prior_eq)}
        group_checks={}
        for label,t in groups.items():
            gates={g+"_match":t[name][g+"_matching_rate"]>=t[clinical][g+"_matching_rate"]-.005 for g in GROUPS}
            for g in GROUPS:
                for ref in (risk,prior_eq):gates[g+"_move_vs_"+ref]=t[name][g+"_move_rate"]<=1.05*t[ref][g+"_move_rate"]
            group_checks[label]=gates
        failures=sum(not v for ref in checks.values() for row in ref.values() for v in row.values())+sum(not v for row in group_checks.values() for v in row.values())
        high=1-sg[name][hm]/sg[risk][hm];lower=1-sg[name][lm]/sg[risk][lm]
        gain=sg[name][match]-sg[prior_eq][match]
        total=1-su[name][los.MOVE]/su[risk][los.MOVE];wait=1-su[name][los.WAIT]/su[runner.PRIOR][los.WAIT]
        hh=[1-t[name][hm]/t[risk][hm] for t in halves];lh=[1-t[name][lm]/t[risk][lm] for t in halves]
        primary=dict(high=high>=.05,high_equity=sg[name][hm]<=1.05*sg[prior_eq][hm],
                     lower=all(sg[name][g+"_move_rate"]<=sg[ref][g+"_move_rate"] for g in ("current_lower","unprotected") for ref in (risk,prior_eq)),
                     high_match=gain>=.005,high_match_risk=sg[name][match]>=sg[risk][match]-.005,total=total>=0,wait=wait>=.01,
                     halves=min(hh)>=0 and min(lh)>=0)
        shortfall=max(0,(.05-high)/.05)+max(0,-lower/.05)+max(0,(.005-gain)/.005)+max(0,-total/.05)+max(0,(.01-wait)/.01)
        candidates[name]=dict(safe=failures==0,checks=checks,group_checks=group_checks,failed_safeguards=failures,primary=primary,
                              failed_primary=sum(not v for v in primary.values()),practical_shortfall=shortfall,high_move_reduction=high,lower_move_reduction=lower,
                              high_match_gain=gain,total_move_reduction=total,wait_reduction=wait,half_high=hh,half_lower=lh,
                              qualified=failures==0 and all(primary.values()),directional=failures==0 and high>0 and lower>=0 and gain>0 and wait>=.01)
    def rank(name):
        c=candidates[name]
        return c["qualified"],c["directional"],c["safe"],-(c["failed_primary"]+c["failed_safeguards"]),-c["practical_shortfall"],name
    chosen=max(candidates,key=rank)
    return dict(chosen=chosen,qualified=candidates[chosen]["qualified"],candidates=candidates,tables=tables,group_tables=groups)


def independent_statistics(result,scenarios,chosen,runner):
    clinical,risk,prior_eq=runner.CLINICAL,runner.RISK,runner.EQUITY
    lookup={(r["scenario"],r["method"]):r for r in result["runs"]}
    scopes,quality,group_quality={},{},{}
    seeds=sorted({s["seed"] for s in scenarios.values()})
    draws=np.random.default_rng(20261222).integers(len(seeds),size=(50000,len(seeds)))
    for label,runs in equity._scopes(result,scenarios).items():
        included={r["scenario"] for r in runs}
        clusters=[[sid for sid in scenarios if sid in included and scenarios[sid]["seed"]==seed] for seed in seeds]
        require(min(map(len,clusters))>0 and len(set(map(len,clusters)))==1,"Unbalanced paired clusters")
        pairs={};groups={}
        for ref in result["methods"]:
            if ref!=chosen:
                pairs[ref]=equity._bootstrap(lookup,clusters,draws,chosen,ref,PAIR_METRICS,"metrics")
                groups[ref]=equity._bootstrap(lookup,clusters,draws,chosen,ref,GROUP_KEYS,"group_metrics")
        scopes[label]=dict(summary=equity._summary(runs),group_summary=equity._group_summary(runs),comparisons=pairs,group_comparisons=groups)
        quality[label]={ref:equity._interval_checks(pairs[ref]) for ref in runner.CONTROLS}
        gates={g+"_match":groups[clinical][g+"_matching_rate"]["lower_95"]>=-.005 for g in GROUPS}
        for g in GROUPS:
            for ref in (risk,prior_eq):gates[g+"_move_vs_"+ref]=groups[ref][g+"_move_rate"]["ratio_upper_95"]<=1.05
        group_quality[label]=gates
    s=scopes["surge"];p,g=s["comparisons"],s["group_comparisons"]
    high=g[risk]["current_high_move_rate"];match=g[prior_eq]["current_high_matching_rate"]
    wait=p[runner.PRIOR][los.WAIT];moves=p[risk][los.MOVE]
    acceptance=dict(high_move_superior=high["upper_95"]<0,high_move_practical=-high["difference"]>=.05*high["reference_mean"],
                    high_move_ni_equity=g[prior_eq]["current_high_move_rate"]["ratio_upper_95"]<=1.05,
                    low_move_no_shift={k+"_vs_"+ref:g[ref][k+"_move_rate"]["difference"]<=0 and g[ref][k+"_move_rate"]["ratio_upper_95"]<=1.05
                                       for k in ("current_lower","unprotected") for ref in (risk,prior_eq)},
                    high_match_superior=match["lower_95"]>0,high_match_practical=match["difference"]>=.005,
                    high_match_ni_risk=g[risk]["current_high_matching_rate"]["lower_95"]>=-.005,
                    total_move_retain=moves["difference"]<=0 and moves["ratio_upper_95"]<=1.05,
                    wait_retain=wait["upper_95"]<0 and -wait["difference"]>=.01*wait["reference_mean"],quality=quality,group_quality=group_quality)
    return dict(chosen=chosen,scopes=scopes,acceptance=acceptance,seed_clusters=len(seeds),bootstrap_draws=len(draws))


def _audit_run(s,r,d,runner,model,wait,first_seed,counts,lookup,archived):
    name=r["method"]
    if (r["scenario"],name) in archived:
        require(r==archived[r["scenario"],name],"Archived control trajectory differs")
        roster.check_metrics(s,r);counts["trajectories"]+=1;counts["decisions"]+=len(r["trace"]);counts["archived_controls_recomputed"]+=1
    elif name in runner.CONTROLS:
        equity._audit_run(s,r,d,runner.equity,model,wait,first_seed,counts,lookup,{})
        return
    else:audit_balanced(s,r,d,runner.RULES[name],model,wait,first_seed,counts,lookup)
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
    import run_balanced_refinement as runner
    stage,sid,s,runs,d,first_seed,lookup,archived=job
    counts={}
    for run in runs:
        name=run["method"];counts[name]=Counter()
        try:_audit_run(s,run,d,runner,_model,_wait,first_seed,counts[name],lookup,archived)
        except Exception as exc:raise AssertionError(f"{stage} / {sid} / {name}: {exc}") from exc
    return counts


def _audit_grid(stage,result,scenarios,d,lookup,archived,start):
    workers=min(6,max(1,int(os.environ.get("BALANCED_AUDIT_WORKERS","6"))))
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
    import run_balanced_refinement as runner
    start=perf_counter()
    result,scenarios,lookup,archived,choice=_authenticate(stage,d,bundle,plan,runner)
    counters=_audit_grid(stage,result,scenarios,d,lookup,archived,start)
    require(equity._summary(result["runs"])==result["summary"] and equity._group_summary(result["runs"])==result["group_summary"],"Independent summaries differ")
    decisions=sum(s["horizon"] for s in scenarios.values())
    for name,c in counters.items():
        require(c["trajectories"]==c["group_metrics_recomputed"]==len(scenarios) and c["decisions"]==decisions,"Incomplete verification")
        if name in runner.RULES:
            require(c["group_ledger_checks"]==c["near_roster_checks"]==decisions and c["independent_balanced_optima"]>0
                    and c["independent_risk_optima"]>0 and c["decision_replays"]>0,"Incomplete balanced checks")
    manifest=result["manifest"];total=sum(counters.values(),Counter())
    report=dict(status="passed",stage=stage,scenarios=len(scenarios),profiles_available=len(lookup),by_method=counters,**total,
                protocol_sha256=manifest["protocol_sha256"],selection_sha256=manifest["selection_sha256"],verifier_sha256=digest(Path(__file__)),
                result_sha256=digest(OUT/f"{stage}.json"),cohort_audit_sha256=digest(OUT/"cohort_audit.json"))
    if stage=="development":
        choice=independent_selection(result,scenarios,runner);require(choice==runner.select(result,scenarios),"Independent selection differs")
        report["selection_recomputed"]=choice
    else:
        stats=independent_statistics(result,scenarios,choice["chosen"],runner)
        require(stats==runner.analyze(result,scenarios,choice["chosen"]),"Independent formal statistics differ")
        report["acceptance_recomputed"]=stats["acceptance"]
        report["primary_pairs_recomputed"]={label:{ref:{**{k:t["comparisons"][ref][k] for k in (los.WAIT,los.MOVE)},
                    **{k:t["group_comparisons"][ref][k] for k in GROUP_KEYS if k.endswith("_rate")}} for ref in runner.CONTROLS} for label,t in stats["scopes"].items()}
    report["audit_seconds"]=perf_counter()-start
    print("Verified",stage,len(scenarios),"scenarios",dict(total),flush=True)
    return result,scenarios,report
