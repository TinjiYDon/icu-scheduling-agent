"""Second development stage with a broader guarded first-match domain."""
from argparse import ArgumentParser
from concurrent.futures import ProcessPoolExecutor,as_completed
from dataclasses import asdict
import json
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import run_transfer_risk as base
from transfer_risk_flexible_policy import RULES as NEW,FlexiblePolicy
from verify_experiment import require

OUT=base.OUT/"extension"
RULES={**base.RULES,**NEW}
METHODS=(*base.CONTROLS,*RULES)
PREDICTIVE=(*base.PREDICTIVE,*NEW)
first=base.first


def sources():
    names=("transfer_risk_flexible_solver.py","transfer_risk_flexible_solver_test.py","transfer_risk_flexible_policy.py",
           "run_transfer_risk_extension.py","verify_transfer_risk_extension.py")
    return {**base.source_hashes(),**{n:base.sha(Path(__file__).with_name(n)) for n in names}}


def freeze():
    d,bundle,old=base.freeze();initial=base.gate()
    require(not initial["qualified"],"Second development was not needed")
    require(all(not (base.OUT/f"{s}{end}").exists() for s in ("confirmation","capacity_sensitivity") for end in (".json","_checkpoint.jsonl")),"Independent pool already opened")
    plan=dict(old,source_sha256=sources(),initial_protocol_sha256=base.sha(base.OUT/"protocol.json"),
              initial_selection_sha256=base.sha(base.OUT/"selection.json"),initial_validation_sha256=base.sha(base.OUT/"development_validation.json"),
              previous_result_sha256=base.sha(base.OUT/"development.json"),rules={k:asdict(v) for k,v in RULES.items()},
              extension="Initial 96 scenes showed strict risk_forecast surge movement reduction 0.65% and one quality failure; all direct deferral counts were zero in surge. Before any 13th data access, add two fixed-roster candidates that may exchange initial matching identities in the same preferred ward and mutually exclusive severity class, preserving score-cutoff first matching totals unless a specific ordinary credit is used. No change to prior results, exact objective or selection gates. risk_flex_equal uses no extra mismatch. risk_flex_credit has 50bp accrued ordinary occupancy, first-match credit limited to 400bp accrued ordinary admissions, at most one per step and original locked/global mismatch bounds; only ordinary patients with six-period discharge probability>=.2 and predicted transfer risk<=.35 can be unpaired or lose an initial match under paid credit. Returns to preference still require extra equal-or-higher severity first matches in same ward/class or short-stay ordinary unpaired credit. No high/protected group match loss or movement increase. Repeat all original and additional arms on the 13th cohort; no post-test tuning.")
    plan=json.loads(json.dumps(plan));OUT.mkdir(exist_ok=True);path=OUT/"protocol.json"
    if path.exists():require(first.load(path)==plan,"Flexible extension protocol changed")
    else:first.save(path,plan)
    return d,bundle,plan


def gate():
    v,c=first.load(OUT/"development_validation.json"),first.load(OUT/"selection.json")
    require(v["status"]=="passed" and v["result_sha256"]==base.sha(OUT/"development.json") and v["protocol_sha256"]==base.sha(OUT/"protocol.json")
            and v["selection_sha256"]==base.sha(OUT/"selection.json") and v["selection_recomputed"]==c,"Flexible selection not verified")
    return c


def select(result,scenarios):
    with patch.object(base,"RULES",RULES),patch.object(base,"PREDICTIVE",PREDICTIVE):return base.select(result,scenarios)


def analyze(result,scenarios,chosen):
    with patch.object(base,"RULES",RULES):return base.analyze(result,scenarios,chosen)


def trajectory(n,s,d):
    if n in NEW:
        # Reuse the same visible-state harness; each worker runs one trajectory
        # at a time and restores the original registry immediately afterwards.
        with patch.object(base,"RULES",RULES),patch.object(base,"TransferRiskPolicy",FlexiblePolicy):
            return base.run_trajectory(n,s,d)
    return base.run_trajectory(n,s,d)


def job(payload):
    rec,names,d=payload
    return rec["id"],[dict(trajectory(n,rec["scenario"],d),scenario=rec["id"]) for n in names]


def run_stage(d,bundle,stage,workers,plan):
    dev=stage=="development"
    if dev:profiles=first.load(base.DEV)["profiles"]
    else:
        gate();a,h,p=base.cohort.verify_sealed()
        require(h==plan["cohort_audit_sha256"] and base.sha(base.TEST)==plan["sealed_test_sha256"],"New cohort seal differs")
        profiles=p["profiles"]
    items=base.records_for(profiles,d,stage,bundle);compute=tuple(NEW) if dev else METHODS
    manifest=dict(protocol_sha256=base.sha(OUT/"protocol.json"),source_sha256=plan["source_sha256"],
                  selection_sha256=None if dev else base.sha(OUT/"selection.json"),methods=list(METHODS),
                  scenarios={r["id"]:r["sha256"] for r in items},archived=plan["previous_result_sha256"] if dev else None)
    path=OUT/f"{stage}.json";checkpoint=OUT/f"{stage}_checkpoint.jsonl";done={}
    if path.exists():require(first.load(path)["manifest"]==manifest,"Flexible stage differs");return
    if checkpoint.exists():
        with checkpoint.open(encoding="utf-8") as stream:
            require(json.loads(next(stream))==manifest,"Flexible checkpoint differs")
            for line in stream:
                if line.strip():x=json.loads(line);done[x["id"]]=x["runs"]
    else:checkpoint.write_text(json.dumps(manifest)+"\n",encoding="utf-8")
    start=perf_counter()
    with checkpoint.open("a",encoding="utf-8") as stream,ProcessPoolExecutor(max_workers=workers,initializer=base.init_worker) as pool:
        for f in as_completed([pool.submit(job,(r,compute,d)) for r in items if r["id"] not in done]):
            sid,runs=f.result();done[sid]=runs
            stream.write(json.dumps(dict(id=sid,runs=runs),ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n");stream.flush()
            if len(done)%8==0 or len(done)==len(items):print(stage,len(done),"/",len(items),round(perf_counter()-start,1),"s",flush=True)
    archived={}
    if dev:
        previous=first.load(base.OUT/"development.json")
        require(previous["manifest"]["scenarios"]==manifest["scenarios"],"Initial development scenarios differ")
        archived={(r["scenario"],r["method"]):r for r in previous["runs"]}
    runs=[]
    for rec in items:
        sid=rec["id"];lookup={r["method"]:r for r in done[sid]}
        runs.extend(archived[sid,n] if dev and n not in NEW else lookup[n] for n in METHODS)
    first.old.compact_save(path,dict(stage=stage,methods=list(METHODS),scenarios=items,runs=runs,manifest=manifest))
    checkpoint.unlink()


def main():
    p=ArgumentParser();p.add_argument("stage",choices=("development","select","confirmation","capacity_sensitivity","verify"));p.add_argument("--workers",type=int,default=12);args=p.parse_args()
    d,bundle,plan=freeze()
    if args.stage=="select":
        from verify_transfer_risk_extension import audit_stage
        r,s,v=audit_stage("development",d,bundle,plan,args.workers);c=select(r,s)
        require(v["selection_recomputed"]==c,"Flexible selection differs")
        first.save(OUT/"selection.json",c);v["selection_sha256"]=base.sha(OUT/"selection.json");first.save(OUT/"development_validation.json",v)
        print("Chosen",c["chosen"],"qualified",c["qualified"],flush=True)
        for n,x in c["candidates"].items():print(n,{k:v for k,v in x.items() if k!="quality"},flush=True)
    elif args.stage=="verify":
        from verify_transfer_risk_extension import audit_stage
        c=gate()["chosen"]
        for stage in ("confirmation","capacity_sensitivity"):
            r,s,v=audit_stage(stage,d,bundle,plan,args.workers);stat=analyze(r,s,c)
            first.save(OUT/f"{stage}_validation.json",v);first.save(OUT/f"{stage}_statistics.json",stat);print(stage,stat["acceptance"],flush=True)
    else:run_stage(d,bundle,args.stage,args.workers,plan)


if __name__=="__main__":main()
