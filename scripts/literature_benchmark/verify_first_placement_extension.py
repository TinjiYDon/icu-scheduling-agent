"""Audit the two prespecified wider admission-placement extensions."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
import zipfile

import verify_first_placement as base
import run_first_placement as first
from evaluation import scenario_digest
from verify_experiment import require
from multistage_policy import safeguarded

load,digest=base.load,base.digest
OUT=first.OUT/"extension"
NEW=("near600_confirm","near600_shortage_confirm")


def _run_hash(run):
    return sha256(json.dumps(run,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()


def _neutral_safe(a,b):
    """Reconstruct the original confirmation safeguards without its improvement OR."""
    eps=1e-8
    return (safeguarded(b,a) and b["ordinary_wait"]<=a["ordinary_wait"]+eps
            and b["new_moves"]<=a["new_moves"]+eps
            and all(b[g+"_moves"]<=a[g+"_moves"]+eps and b[g+"_matching_rate"]>=a[g+"_matching_rate"]-.005-eps
                    for g in ("high","lower","protected","ordinary"))
            and b["first_high_rate"]>=a["first_high_rate"]-eps and b["first_all_rate"]>=a["first_all_rate"]-.005-eps)


def audit_extension_candidate(s,run,d,cfg,first_seed,counts,lookup):
    """Audit all frozen placement rules, changing only eligible paired acceptance."""
    strict=base._confirm_ok;relax=run["method"]=="near600_shortage_confirm";neutral={}
    require(cfg.epsilon==600 and cfg.mode=="near" and cfg.confirm and cfg.adaptive and cfg.allow_neutral==relax,"Wider placement config differs")
    for step in run["trace"]:
        trace=step["guard"]["placement"];alt=trace["alternate"]
        eligible=False
        if alt is not None:
            anchor=alt["anchor"]
            eligible=relax and bool(trace["forecast_horizon"]) and (alt["high_first_matches"]>anchor["high_first_matches"] or alt["first_matches"]>anchor["first_matches"] or alt["shortage"]<anchor["shortage"])
        pairs=[trace[k] for k in ("forecast_plan","forecast_validation") if trace[k] is not None]
        for a,b in pairs:neutral[id(a)]=(a,b,eligible)
        require(trace["forecast_neutral_allowed"]==eligible,"Neutral eligibility differs")
        used=False
        if trace["accepted"]:
            require(len(pairs)==2,"Accepted wider placement lacked both paired confirmations")
            require(all(strict(a,b) or (eligible and _neutral_safe(a,b)) for a,b in pairs),"Relaxed confirmation violated safeguard")
            used=any(not strict(a,b) for a,b in pairs)
            counts["neutral_acceptances"]+=int(used)
        require(trace["forecast_neutral_used"]==used,"Neutral acceptance audit differs")
        counts["neutral_eligible_steps"]+=int(eligible)
    def confirm(a,b):
        row=neutral.get(id(a))
        require(row is not None and row[0] is a and row[1] is b,"Unknown paired confirmation context")
        return strict(a,b) or (row[2] and _neutral_safe(a,b))
    with patch.object(base,"_confirm_ok",confirm):
        base.audit_candidate(s,run,d,cfg,first_seed,counts,lookup)
    require(run["metrics"]["neutral_forecast_accepted"]==counts["neutral_acceptances"],"Neutral acceptance aggregate differs")
    counts["wider_policy_checks"]+=len(run["trace"])


def _init():
    base._init()


def _job(job):
    import run_first_placement_extension as runner
    stage,sid,s,runs,d,first_seed,lookup,archive=job;counts={}
    for run in runs:
        n=run["method"];c=counts[n]=Counter()
        try:
            if n in archive:
                require(_run_hash(run)==archive[n],"Archived first-placement run differs")
                base.roster.check_metrics(s,run)
                c["trajectories"]+=1;c["decisions"]+=len(run["trace"]);c["archived_first_round_recomputed"]+=1
            elif n in runner.CONTROLS:
                base.prior._audit_run(s,run,d,first.prior,base._model,base._wait,first_seed,c,lookup,{})
            elif n in NEW:
                audit_extension_candidate(s,run,d,runner.RULES[n],first_seed,c,lookup)
            else:
                base.audit_candidate(s,run,d,first.RULES[n],first_seed,c,lookup)
            require(base.placement_metrics(s,run)==run["placement_metrics"] and base.equity.independent_group_metrics(s,run)==run["group_metrics"],"Independent realized metrics differ")
            c["placement_metrics_recomputed"]+=1
        except Exception as exc:raise AssertionError(f"{stage} / {sid} / {n}: {exc}") from exc
    return counts

def _authenticate_original():
    protocol=load(first.OUT/"protocol.json")
    selection=load(first.OUT/"selection.json");validation=load(first.OUT/"development_validation.json")
    hashes={k:digest(first.OUT/f) for k,f in (("protocol","protocol.json"),("selection","selection.json"),("development","development.json"),("validation","development_validation.json"))}
    require(validation["status"]=="passed" and validation["protocol_sha256"]==hashes["protocol"]
            and validation["result_sha256"]==hashes["development"] and validation["selection_sha256"]==hashes["selection"]
            and validation["selection_recomputed"]==selection and validation["verifier_sha256"]==digest(Path(base.__file__))
            and not selection["qualified"] and not any(r["qualified"] for r in selection["candidates"].values()),"Original development gate differs")
    require(protocol["source_sha256"]==first.source_hashes() and all(digest(Path(first.__file__).with_name(n))==h for n,h in protocol["source_sha256"].items()),"Original frozen sources differ")
    old,checkpoint=base._authenticate_interruption(protocol)
    for key,name in (("previous_protocol_sha256","protocol.json"),("previous_selection_sha256","selection.json"),("previous_result_sha256","confirmation.json"),
                     ("previous_validation_sha256","confirmation_validation.json"),("previous_clarification_sha256","protocol_clarification.json")):
        require(protocol[key]==digest(first.prior.OUT/name),"Eleventh archive evidence differs")
    old_validation=load(first.prior.OUT/"confirmation_validation.json")
    require(old_validation["status"]=="passed" and old_validation["result_sha256"]==protocol["previous_result_sha256"]
            and old_validation["protocol_sha256"]==protocol["previous_protocol_sha256"] and old_validation["selection_sha256"]==protocol["previous_selection_sha256"]
            and old_validation["verifier_sha256"]==digest(Path(base.prior.__file__)),"Eleventh validation differs")
    require(digest(first.DEV)==protocol["development_cohort_sha256"] and protocol["prediction_selection_sha256"]==digest(first.prior.balance.equity.churn.los.PREDICTION),"Development cohort or prediction selection differs")
    audit_hash=digest(first.OUT/"cohort_audit.json");audit=load(first.OUT/"cohort_audit.json")
    require(audit_hash==protocol["cohort_audit_sha256"] and (first.OUT/"cohort_audit.sha256").read_text().split()==[audit_hash,"cohort_audit.json"]
            and audit["files"][first.TEST.stem]["sha256"]==protocol["sealed_test_sha256"],"Twelfth seal differs")
    prior_audit,prior_hash,_,profile_payload=base.cohort.verify_prior()
    require(audit["prior_balanced_audit_sha256"]==prior_hash and audit["prior_balanced_files"]==prior_audit["files"]
            and all(audit[k]==prior_audit[k] for k in base.cohort.CHAIN_KEYS+base.cohort.PROTOCOL_KEYS)
            and audit["exact_eleventh_reconstruction"] and audit["eleventh_profiles_reconstructed"]==1328
            and audit["disjoint_subjects"] and audit["original_exclusions_applied"] and audit["uses_no_post_h24_predictors"]
            and (audit["candidate_rank_start"],audit["candidate_rank_end"],audit["candidate_count"])==(32501,35500,3000),"Independent cohort provenance differs")
    original=load(first.OUT/"development.json")
    require(original["stage"]=="development" and original["methods"]==[*first.CONTROLS,*first.RULES]
            and original["manifest"]["protocol_sha256"]==hashes["protocol"] and original["manifest"]["source_sha256"]==protocol["source_sha256"]
            and original["manifest"]["selection_sha256"] is None and original["manifest"]["archived_controls"]==protocol["previous_result_sha256"]
            and original["manifest"]["interrupted_checkpoint_sha256"]==protocol["interrupted_checkpoint_sha256"],"Original development manifest differs")
    base._interrupted_runs(original,protocol,old,checkpoint)
    hashes_per_run={(r["scenario"],r["method"]):_run_hash(r) for r in original["runs"]}
    scenes=original["manifest"]["scenarios"]
    require(len(scenes)==96 and len(hashes_per_run)==len(original["runs"])==96*11
            and hashes_per_run.keys()=={(sid,n) for sid in scenes for n in original["methods"]},"Original paired grid differs")
    return protocol,selection,validation,hashes,hashes_per_run,scenes,profile_payload

def authenticate(stage,d,bundle,plan,runner):
    dev=stage=="development"
    protocol,selection,validation,first_hashes,archive,old_scenes,payload=_authenticate_original()
    require(json.loads(json.dumps(plan))==load(OUT/"protocol.json") and plan["design"]==d
            and all(json.loads(json.dumps(plan[k]))==v for k,v in protocol.items() if k not in ("source_sha256","rules"))
            and plan["source_sha256"]==runner.source_hashes() and all(digest(Path(runner.__file__).with_name(k))==v for k,v in plan["source_sha256"].items())
            and plan["first_round_protocol_sha256"]==first_hashes["protocol"] and plan["previous_development_sha256"]==first_hashes["development"]
            and plan["previous_development_validation_sha256"]==first_hashes["validation"] and plan["previous_development_selection_sha256"]==first_hashes["selection"]
            and plan["initial_selection"]==selection["chosen"] and plan["additional_rules"]==list(NEW)
            and plan["controls"]==list(first.CONTROLS) and plan["rules"]=={n:asdict(c) for n,c in runner.RULES.items()}
            and set(runner.RULES)==set(first.RULES)|set(NEW),"Frozen extension protocol differs")
    for n in NEW:
        cfg=runner.RULES[n]
        require((cfg.mode,cfg.objective_mode,cfg.epsilon,cfg.adaptive,cfg.confirm,cfg.allow_neutral)==("near","first",600,True,True,n==NEW[1]),"Extension rule differs")
    names=list(first.CONTROLS);choice=None
    if dev:names.extend(runner.RULES)
    else:
        choice=runner.gate();report=load(OUT/"development_validation.json")
        require(report["verifier_sha256"]==digest(Path(__file__)) and choice["chosen"] in runner.RULES
                and choice["qualified"]==choice["candidates"][choice["chosen"]]["qualified"],"Extension gate verifier differs")
        names.append(choice["chosen"]);audit,_,payload=base.cohort.verify_sealed()
        # No twelfth patient data is accessed before the independently authenticated gate.
        source=base.cohort.los.base
        with zipfile.ZipFile(source.ARCHIVE) as raw:
            infos={n:raw.getinfo(v["member"]) for n,v in audit["source_members"].items()}
            require({n:source.source_metadata(v) for n,v in infos.items()}==audit["source_members"],"ZIP source fingerprint differs")
            excluded,exclusions=source.excluded_subjects();counts=Counter()
            stays=source.choose_stays(raw,infos["icustays"],excluded,35500,counts)
            require(len(excluded)==202 and exclusions==audit["exclusions"] and len(stays)==35500 and list(stays)==sorted(stays)
                    and not stays.keys()&excluded and dict(counts)==audit["selection_counts"],"Raw candidate selection differs")
        archive={}
    beds,seeds,layout,levels=runner.SPECS[stage];spec=dict(beds=list(beds),seeds=list(seeds),layout=layout,loads=list(levels))
    require(spec==plan["stages"][stage] and len(beds)*len(seeds)*len(levels)=={"development":96,"confirmation":192,"capacity_sensitivity":16}[stage],"Frozen grid differs")
    hashes,lookup=base.los._grid(payload["profiles"],d,bundle,spec)
    if dev:require(hashes==old_scenes,"Extension development scenarios differ from first round")
    manifest=dict(protocol_sha256=digest(OUT/"protocol.json"),source_sha256=plan["source_sha256"],selection_sha256=None if dev else digest(OUT/"selection.json"),
                  methods=names,scenarios=hashes,archived_controls=first_hashes["development"] if dev else None)
    result=load(OUT/f"{stage}.json")
    require(result["manifest"]==manifest and result["stage"]==stage and result["methods"]==names,"Extension result manifest differs")
    scenarios={}
    for item in result["scenarios"]:
        sid,s=item["id"],item["scenario"];s["zones"]={int(k):v for k,v in s["zones"].items()}
        require(sid not in scenarios and hashes[sid]==item["sha256"]==scenario_digest(s),"Scenario hash differs")
        ids={p["profile_id"] for p in s["patients"].values()}
        require(len(ids)==len(s["patients"]) and ids<=lookup.keys(),"Unknown or repeated profile")
        scenarios[sid]=s
    pairs={(sid,n) for sid in hashes for n in names}
    require(scenarios.keys()==hashes.keys() and len(result["runs"])==len(pairs) and {(r["scenario"],r["method"]) for r in result["runs"]}==pairs,"Incomplete paired extension grid")
    return result,scenarios,lookup,archive,choice


def audit_stage(stage,d,bundle,plan):
    import run_first_placement_extension as runner
    start=perf_counter();result,scenarios,lookup,archive,choice=authenticate(stage,d,bundle,plan,runner)
    counters={n:Counter() for n in result["methods"]};first_seed=min(s["seed"] for s in scenarios.values());grouped={sid:[] for sid in scenarios}
    for r in result["runs"]:grouped[r["scenario"]].append(r)
    def jobs():
        for sid,s in scenarios.items():
            local={p["profile_id"]:lookup[p["profile_id"]] for p in s["patients"].values()}
            hashes={n:archive[sid,n] for n in counters if (sid,n) in archive}
            yield stage,sid,s,grouped[sid],d,first_seed,local,hashes
    with ProcessPoolExecutor(max_workers=min(6,max(1,int(os.getenv("PLACEMENT_EXT_AUDIT_WORKERS","6")))),initializer=_init) as pool:
        for i,counts in enumerate(pool.map(_job,jobs()),1):
            require(counts.keys()==counters.keys(),"Incomplete scenario audit")
            for n,c in counts.items():counters[n].update(c)
            if i%8==0:print("Verified extension",stage,i,"/",len(scenarios),"scenarios",round(perf_counter()-start,1),"s",flush=True)
    require(base.equity._summary(result["runs"])==result["summary"] and base.equity._group_summary(result["runs"])==result["group_summary"]
            and base._placement_summary(result["runs"])==result["placement_summary"],"Independent summaries differ")
    decisions=sum(s["horizon"] for s in scenarios.values())
    for n,c in counters.items():
        require(c["trajectories"]==c["placement_metrics_recomputed"]==len(scenarios) and c["decisions"]==decisions,"Incomplete trajectory checks")
        if stage=="development" and n not in NEW:
            require(c["archived_first_round_recomputed"]==len(scenarios),"Archive trace authentication incomplete")
        elif n in runner.RULES:
            require(c["forecast_evaluation_checks"]==decisions and c["projection_checks"]==c["group_and_roster_bounds"] and c["baseline_replays"]>0
                    and c["independent_placement_optima"]>0 and c["independent_recovered_optima"]==c["placement_recovered"],"Incomplete first-placement candidate audit")
            if n in NEW:require(c["wider_policy_checks"]==decisions,"Incomplete wider admission-policy checks")
        if n==NEW[0]:require(c["neutral_acceptances"]==c["neutral_eligible_steps"]==0,"Strict candidate accepted neutral forecasts")
    manifest=result["manifest"];total=sum(counters.values(),Counter())
    report=dict(status="passed",stage=stage,scenarios=len(scenarios),profiles_available=len(lookup),by_method=counters,**total,
                protocol_sha256=manifest["protocol_sha256"],selection_sha256=manifest["selection_sha256"],verifier_sha256=digest(Path(__file__)),
                result_sha256=digest(OUT/f"{stage}.json"),cohort_audit_sha256=digest(first.OUT/"cohort_audit.json"))
    # The frozen independent ranking and bootstrap routines accept the combined rule
    # registry for this call. No previous source file or persistent registry is modified.
    with patch.object(base,"runner",runner):
        if stage=="development":
            choice=base.independent_selection(result,scenarios)
            require(choice==runner.select(result,scenarios),"Independent combined selection differs")
            report["selection_recomputed"]=choice
        else:
            stats=base.independent_statistics(result,scenarios,choice["chosen"])
            require(stats==runner.analyze(result,scenarios,choice["chosen"]),"Independent formal statistics differ")
            report["acceptance_recomputed"]=stats["acceptance"]
            report["primary_pairs_recomputed"]={label:{ref:{**{k:t["comparisons"][ref][k] for k in (base.los.WAIT,base.los.MOVE)},
                        **{k:t["placement_comparisons"][ref][k] for k in ("all_new_moves_per_100_patient_days","high_new_first_match_rate","ordinary_mean_wait_h")}} for ref in runner.CONTROLS} for label,t in stats["scopes"].items()}
    report["audit_seconds"]=perf_counter()-start
    print("Verified extension",stage,len(scenarios),"scenarios",dict(total),flush=True)
    return result,scenarios,report
