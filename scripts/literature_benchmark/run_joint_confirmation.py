"""Rebuild the previous baseline, test online decisions and certify oracle variants."""
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from time import perf_counter
import argparse
import json

from freeze_joint_protocol import OUT, BASE, sha, load, protocol, ARCHIVE, HERE
import joint_certify as cert
import run_joint_online as online
import run_proactive_refinement as baseline
from run_joint_windows import materialize, metrics


def scenarios():
    import prepare_joint_cohort as clinical
    import run_transfer_risk as data
    from clinical_los_model import load_bundle
    import run_clinical_los_schedule as los
    cfg=load(OUT/"protocol.json")
    assert protocol()=={k:v for k,v in cfg.items() if k!="frozen_at"}
    previous=load(ARCHIVE/"protocol.json")
    assert all(sha(HERE/n)==v for n,v in previous["source_sha256"].items())
    assert sha(data.OUT/"prediction_model.json")==previous["prediction_model_sha256"]
    assert sha(los.PREDICTION)==load(los.OUT/"schedule_protocol.json")["prediction_selection_sha256"]
    audit,audit_hash,payload=clinical.verify_sealed()
    assert [audit["candidate_rank_start"],audit["candidate_rank_end"]]==cfg["test_ranks"]
    bundle=load_bundle()
    items=[]
    for layout,spec in cfg["designs"].items():
        stage="joint_"+layout
        data.SPECS[stage]=spec
        items.extend(data.records_for(payload["profiles"],online.DESIGN,stage,bundle))
    assert len(items)==len({x["id"] for x in items})==56
    assert all(x["scenario"]["step_hours"]==2 and x["scenario"]["horizon"]==60 for x in items)
    return cfg,audit_hash,items


def init():
    online.init()
    baseline.MODEL=online.MODEL


def run(item,names):
    s=item["scenario"]
    ref=baseline.run_trajectory(BASE,s,online.DESIGN)["trace"]
    plans=[x["assignment"] for x in ref]
    assert not cert.verify_episode(s,ref,plans,False)[0]
    result=dict(id=item["id"],seed=s["seed"],layout=s["layout"],scenario_sha256=item["sha256"],
                reference=plans,base=metrics(s,ref),arms={})
    for n in names:
        r=online.execute(s,ref,n)
        locks,stats=cert.verify_episode(s,ref,r["assignments"],False)
        assert not locks and not stats["tie_difference"]
        result["arms"][n]=dict(**r,priority=stats)
    return result


def offline(item,row):
    s=item["scenario"]
    assert row["scenario_sha256"]==item["sha256"]
    trace=materialize(s,row["reference"])
    result=cert.task((item["id"],s,trace,0))
    assert result["base"]==row["base"]
    return result


def read(path):
    with path.open(encoding="utf8") as f:
        head=json.loads(next(f))
        rows=list(map(json.loads,f))
        keyed={x["id"]:x for x in rows}
        assert len(keyed)==len(rows)
        return head,keyed


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--workers",type=int,default=10)
    args=parser.parse_args()
    start=perf_counter()
    cfg,audit_hash,items=scenarios()
    names=[cfg["primary"]]+cfg["other_online"]
    header=dict(protocol=sha(OUT/"protocol.json"),cohort=audit_hash,runner=sha(Path(__file__)),
                inputs={x["id"]:x["sha256"] for x in items})
    with ProcessPoolExecutor(max_workers=args.workers,initializer=init) as pool:
        for stage in ("confirmation","oracle"):
            path=OUT/(stage+".jsonl")
            if not path.exists():
                with path.open("x",encoding="utf8") as f:
                    f.write(json.dumps(header)+"\n")
            meta,done=read(path)
            assert meta==header
            if stage=="oracle":
                _,base=read(OUT/"confirmation.jsonl")
            tasks={pool.submit(run,x,names) if stage=="confirmation" else pool.submit(offline,x,base[x["id"]]):x["id"]
                   for x in items if x["id"] not in done}
            with path.open("a",encoding="utf8") as f:
                for job in as_completed(tasks):
                    result=job.result()
                    assert result["id"]==tasks[job]
                    f.write(json.dumps(result,separators=(",",":"),allow_nan=False)+"\n")
                    f.flush()
                    done[result["id"]]=result
                    if len(done)%8==0:
                        print(stage,len(done),round(perf_counter()-start,1),flush=True)
            assert set(done)==set(header["inputs"])


if __name__=="__main__":
    main()

