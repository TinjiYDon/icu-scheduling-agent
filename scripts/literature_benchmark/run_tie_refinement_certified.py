"""Speed-only certificate amendment of the second tie development, then test."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from statistics import mean
from time import perf_counter
import json

from evaluation import check_assignment, score_at, simulate
from run_stability_benchmark import CONFIGS, HIGH, pressure_for, summarize, save, load
from run_tie_optimization import RULES, DEV_TARGET
from run_tie_refinement import OUT, COHORT, BASE, FIRST, REF_RULES, SPECS, prepare, features, policy_for as prior_policy, refined_trajectory as prior_trajectory, scenarios_for, sha
from stability_model import priority_cutoff
from tie_choice_certified import CertifiedTieChoice
from verify_tie_refinement import audit, select, analyze, timings, replay, same_state, clinical_check, states
from verify_stability_benchmark import require


def policy_for(name,s,d):
    if name in (BASE,FIRST):
        return prior_policy(name,s,d)
    old,_=REF_RULES[name]
    return CertifiedTieChoice(CONFIGS["budget_010"],pressure_for(s,d),"pressure_queue",RULES[old][0])


def certified_trajectory(name,s,d,p):
    if name in (BASE,FIRST):
        return prior_trajectory(name,s,d,p)
    policy=policy_for(name,s,d)
    admitted={q:0 for q in s["initial"]};history=Counter();audits=[];tick=0

    def decide(rows,zones,previous,M):
        nonlocal tick
        features(rows,s,d,p,previous,admitted,tick,history,name)
        start=perf_counter()
        assignment=policy(rows,zones,previous,M)
        elapsed=perf_counter()-start
        f=check_assignment(rows,zones,previous,M,assignment)
        require(f[1]==priority_cutoff(rows,zones,previous)[3],"Raw priority changed")
        audits.append(dict(guard=dict(policy.last_audit),solver_stats=dict(policy.last_stats),solver_seconds=elapsed))
        history.update(q for q,b in previous.items() if assignment[q]!=b)
        admitted.update({q:tick for q in set(assignment)-set(previous)})
        tick+=1
        return assignment

    r=simulate(s,decide,s["move_budget"],HIGH)
    require(r["metrics"]["fallback_count"]==0 and len(audits)==s["horizon"],"Certified rolling fallback")
    previous=dict(s["initial"]);high=0
    for t,step in enumerate(r["trace"]):
        step.update(audits[t]);step["priority_loss"]=0
        high+=sum(score_at(s["patients"][q],t)>=HIGH for q,b in previous.items() if q in step["assignment"] and step["assignment"][q]!=b)
        previous=step["assignment"]
    r["metrics"].update(repeat_moves=sum(max(0,v-1) for v in history.values()),high_score_moves=high,priority_loss_steps=0,solver_mean_ms=1000*mean(a["solver_seconds"] for a in audits))
    return dict(method=name,**r)


def certified_plan():
    dev,d,p=prepare()
    plan=dict(base_protocol_sha256=sha(OUT/"protocol.json"),stable_development_sha256=sha(OUT/"development.json"),
              stable_selection_sha256=sha(OUT/"selection.json"),stable_timing_sha256=sha(OUT/"development_timing.json"),
              certificate="For each strict original optimum, T is bounded below by the least q cutoff admission contributions plus nonnegative residual mismatch/movement costs. Add safe old-mismatch lower bound when applicable. If default T attains bound, skip additional tie optimization. Otherwise solve exact T and preserve default whenever equal. Identical decisions to stable wrapper; only speed changes.",
              selection="Same already-frozen development cases, outcome metrics, safeguard thresholds, half-seed consistency and ranking. Replace only same-state timing evidence with certified method; no fourth-pool outcomes used. Verify selected policy's entire archived development trajectories return identical concrete assignments.",
              code_sha256={name:sha(Path(__file__).with_name(name)) for name in ("run_tie_refinement_certified.py","tie_choice_certified.py","tie_choice.py","run_tie_refinement.py","verify_tie_refinement.py","pressure_tie.py","pressure_exact.py")})
    path=OUT/"certified_protocol.json"
    if path.exists():
        require(load(path)==plan,"Certified amendment changed")
    else:
        save(path,plan)
    return dev,d,p,plan


def certify_development(dev,d,p):
    result,s,counts=audit("development",dev,d,p)
    new_timing=timings(result,s,d,p,result["methods"],policy_for)
    choice=select(result,s,new_timing)
    selected=choice["chosen"]
    proof=Counter()
    # Independent identity check on the selected method's own archived
    # trajectories and all base states; no change in selection outcomes.
    if selected:
        for r in result["runs"]:
            if r["method"] not in (BASE,selected):continue
            scenario=s[r["scenario"]]
            for st in states(scenario,r):
                stable=same_state(selected,scenario,d,p,st,prior_policy)
                certified=same_state(selected,scenario,d,p,st,policy_for)
                require(stable["new_tie_cost"]==certified["new_tie_cost"] and stable["old_tie_cost"]==certified["old_tie_cost"],"Certified fourth cost differs")
                if r["method"]==selected:
                    require(certified["identical_assignment"] and stable["identical_assignment"],"Certified changed selected development trajectory")
                    proof["identical_selected_trajectory_states"]+=1
                else:
                    require(stable["identical_assignment"]==certified["identical_assignment"],"Certificate changed baseline preservation choice")
                    proof["base_states_checked"]+=1
    save(OUT/"certified_development_timing.json",new_timing)
    save(OUT/"certified_selection.json",choice)
    save(OUT/"certificate_validation.json",dict(status="passed",proof=dict(proof),stable_development=counts))
    print("Certified selection",selected,"qualified",choice["qualified"],"joint target",choice["joint_development_target"],flush=True)
    for name,c in choice["candidates"].items():print(name,c,flush=True)


def methods_for(stage):
    chosen=load(OUT/"certified_selection.json")["chosen"]
    if not chosen:
        raise RuntimeError("No safe directional choice")
    return tuple(dict.fromkeys((BASE,FIRST,chosen,"preserve_previous","preserve_fifo")))


def one_job(payload):
    sid,s,methods,d,p=payload
    start=perf_counter()
    return sid,[dict(scenario=sid,**certified_trajectory(n,s,d,p)) for n in methods],perf_counter()-start


def run_stage(d,p,stage,workers):
    records=scenarios_for(load(COHORT)["profiles"],d,stage)
    methods=methods_for(stage)
    manifest=dict(protocol_sha256=sha(OUT/"protocol.json"),certified_protocol_sha256=sha(OUT/"certified_protocol.json"),selection_sha256=sha(OUT/"certified_selection.json"),
                  scenario_hashes={s["id"]:s["sha256"] for s in records},methods=list(methods),source_sha256=load(OUT/"certified_protocol.json")["code_sha256"])
    checkpoint=OUT/f"certified_{stage}_checkpoint.jsonl";done={}
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Certified checkpoint mismatch")
            for line in stream:
                if line.strip():
                    x=json.loads(line);done[x["id"]]=x["runs"]
    else:
        checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    jobs=[(x["id"],x["scenario"],methods,d,p) for x in records if x["id"] not in done]
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            for future in as_completed([executor.submit(one_job,j) for j in jobs]):
                sid,runs,elapsed=future.result();done[sid]=runs
                stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
                if len(done)%24==0 or len(done)==len(records):print(f"certified {stage} {len(done)}/{len(records)} {perf_counter()-start:.1f}s",flush=True)
    runs=[r for item in records for r in done[item["id"]]]
    result=dict(stage=stage,scenarios=records,runs=runs,methods=list(methods),summary=summarize(runs),manifest=manifest)
    save(OUT/f"certified_{stage}.json",result)
    try:
        checkpoint.unlink()
    except PermissionError:
        print("Saved complete result; checkpoint cleanup deferred",flush=True)


def verify_stage(d,p,stage):
    choice=load(OUT/"certified_selection.json");chosen=choice["chosen"]
    old=load(OUT/"development.json");sc={x["id"]:x["scenario"] for x in old["scenarios"]}
    require(select(old,sc,load(OUT/"certified_development_timing.json"))==choice,"Certified selection differs")
    path=OUT/f"certified_{stage}.json"
    r,s,v=audit(stage,load(COHORT)["profiles"],d,p,result_path=path,selection_path=OUT/"certified_selection.json",expected_methods=methods_for(stage))
    require(r["manifest"]["certified_protocol_sha256"]==sha(OUT/"certified_protocol.json"),"Certified protocol mismatch")
    stats=analyze(r,s,chosen);proof=replay(r,s,d,p,chosen,policy_for);timing=timings(r,s,d,p,(BASE,chosen),policy_for)
    stats["acceptance"]["same_state_time_ratio"]=timing["summary"][chosen]["median_paired_time_ratio"]<=DEV_TARGET["max_median_time_ratio"]
    save(OUT/f"certified_{stage}_validation.json",dict(status="passed",**v,clinical=clinical_check(),replay=proof))
    save(OUT/f"certified_{stage}_statistics.json",stats);save(OUT/f"certified_{stage}_timing.json",timing)
    print(stage,stats["acceptance"],proof,flush=True)


def main():
    parser=argparse.ArgumentParser();parser.add_argument("stage",choices=("select","confirmation","capacity_sensitivity","verify"));parser.add_argument("--workers",type=int,default=4);args=parser.parse_args()
    dev,d,p,_=certified_plan()
    if args.stage=="select":certify_development(dev,d,p)
    elif args.stage=="verify":
        for stage in ("confirmation","capacity_sensitivity"):verify_stage(d,p,stage)
    else:run_stage(d,p,args.stage,args.workers)


if __name__=="__main__":
    main()
