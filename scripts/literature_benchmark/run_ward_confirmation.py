"""Run the frozen, paired fifteenth-cohort experiment without reading future events at decisions."""
from concurrent.futures import ProcessPoolExecutor, as_completed
from time import perf_counter
from pathlib import Path
import json
import argparse

from clinical_los_model import load_bundle
import run_clinical_los_schedule as los
from evaluation import scenario_digest
from recourse_archive import BASE
from freeze_ward_competition import specification
from run_joint_confirmation import init,baseline,read
import run_joint_online as online
from run_ward_development import run_one,report
import run_transfer_risk as data
from run_stability_benchmark import make_scenario
from ward_competition_data import OUT,HERE,sha,load
import prepare_competition_cohort as cohort


def independent():
    cfg = load(OUT/"protocol.json")
    assert specification()=={k:v for k,v in cfg.items() if k!="frozen_at"}
    audit,digest,patients = cohort.verify_sealed()
    assert [audit["candidate_rank_start"],audit["candidate_rank_end"]]==cfg["test_ranks"]
    assert sha(los.PREDICTION)==load(los.OUT/"schedule_protocol.json")["prediction_selection_sha256"]
    # Predict once for all subjects using only the pre-h24 covariates and initial grade.
    profiles = patients["profiles"]
    visible = [dict(zone=p["zone"],scores=[p["scores"][0]],features=p["features"]) for p in profiles]
    bundle = load_bundle()
    import numpy as np
    grid,clinical = bundle.predict_curves(visible,mode="clinical")
    grid2,score = bundle.predict_curves(visible,mode="score")
    assert np.array_equal(grid,grid2) and grid[0]==0 and np.all(np.diff(grid)>0)
    for arr in (clinical,score):
        assert arr.shape==(len(profiles),len(grid)) and np.all(np.isfinite(arr))
        assert np.all(arr[:,0]==0) and np.all(arr[:,-1]==1) and np.all(np.diff(arr,axis=1)>=-1e-12)
    curves = {p["profile_id"]:(a.tolist(),b.tolist()) for p,a,b in
              zip(profiles,clinical.round(10),score.round(10),strict=True)}
    items = []
    used = set()
    for group,(sizes,seeds,layout,loads) in cfg["groups"].items():
        for beds in sizes:
            for level in loads:
                for seed in seeds:
                    s = make_scenario(profiles,online.DESIGN,seed=seed,beds=beds,level=level,layout=layout)
                    assert s["horizon"]==cfg["horizon"] and s["step_hours"]==cfg["hours"]
                    s["los_knots"] = grid.tolist()
                    for p in s["patients"].values():
                        pid = p["profile_id"]
                        used.add(pid)
                        p["clinical_cdf"],p["score_cdf"] = curves[pid]
                    sid = f"{layout}-{beds}-{level}-{seed}"
                    items.append((sid,s,group))
    assert len(items)==len({sid for sid,s,group in items})==136
    head = dict(protocol=sha(OUT/"protocol.json"),cohort=digest,runner=sha(Path(__file__)),
                profiles_used=len(used),cases=audit["complete"],inputs={sid:scenario_digest(s) for sid,s,_ in items})
    return cfg,head,items


def task(item,names):
    sid,s,group = item
    base = baseline.run_trajectory(BASE,s,online.DESIGN)
    ref = [x["assignment"] for x in base["trace"]]
    record = run_one(sid,s,ref,names)
    assert not any("failed" in r for r in record["arms"].values())
    record.update(group=group,reference=ref,scenario_sha256=scenario_digest(s))
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers",type=int,default=10)
    args = parser.parse_args()
    start = perf_counter()
    cfg,head,items = independent()
    path = OUT/"confirmation.jsonl"
    if not path.exists():
        with path.open("x") as f:
            f.write(json.dumps(head)+"\n")
    saved,done = read(path)
    assert saved==head
    # Largest jobs first. Pair each decision rule with the same baseline stream.
    items.sort(key=lambda item:-len(item[1]["zones"]))
    with ProcessPoolExecutor(max_workers=args.workers,initializer=init) as pool,path.open("a") as stream:
        tasks = {pool.submit(task,item,list(cfg["variants"])):item[0] for item in items if item[0] not in done}
        for future in as_completed(tasks):
            record = future.result()
            assert record["id"]==tasks[future]
            done[record["id"]] = record
            stream.write(json.dumps(record,separators=(",",":"),allow_nan=False)+"\n")
            stream.flush()
            if len(done)%8==0:
                print(len(done),round(perf_counter()-start,1),flush=True)
    assert set(done)==set(head["inputs"])
    for group in cfg["groups"]:
        print(group,flush=True)
        report([r for r in done.values() if r["group"]==group])


if __name__=="__main__":
    main()

