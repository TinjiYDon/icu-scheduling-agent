"""Rebuild all 15th-cohort episodes and the chosen 14th-cohort development variants."""
import argparse
import json
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor,as_completed
from time import perf_counter

from audit_ward_policy import exposure,inspect_plan,prediction_diagnostics
from run_ward_confirmation import independent
from run_joint_confirmation import init,baseline,read
from recourse_archive import BASE
from ward_competition_data import HERE,OUT,load,sha,development
from ward_competition import rollout
import run_joint_online as online


def compare_metrics(original,rebuilt):
    assert original.keys()==rebuilt.keys()
    for k,v in original.items():
        assert v==rebuilt[k] or abs(v-rebuilt[k])<1e-9,(k,v,rebuilt[k])


def check(sid,s,group,ref,data,cfg,confirm):
    base = exposure(s,ref)
    cert = {}
    predictions = {}
    stats = {}
    for n in ["base",*cfg["variants"]]:
        plans = ref if n=="base" else data["arms"][n]["assignments"]
        values,counts = inspect_plan(s,ref,plans,base,cert)
        saved = data["base"] if n=="base" else data["arms"][n]["metrics"]
        compare_metrics(saved,values)
        events = [] if n=="base" else data["arms"][n]["events"]
        counts["repairs"] = sum(e["repair"] for e in events)
        counts["different_periods"] = sum(e["changed"] for e in events)
        assert all(abs(values[k]-data["base"][k])<1e-9 for k in
                   ("ordinary_mean_wait_h","ordinary_weighted_wait_h","weighted_wait_h_per_applicant",
                    "high_mean_wait_h","admission_rate","occupied_patient_h"))
        stats[n] = dict(metrics=values,counts=counts)
    primary = data["arms"][cfg["primary"]]["assignments"]
    diff = stats[cfg["primary"]]["counts"]["different_wards"]
    if diff or s["seed"]%100==1:
        # Recompute all changed primary episodes outside the shared variant cache.
        if confirm:
            rerun = baseline.run_trajectory(BASE,s,online.DESIGN)
            assert [x["assignment"] for x in rerun["trace"]]==ref
        proposal = rollout(s,ref,cfg["primary"],online.MODEL,predictions)
        assert proposal["assignments"]==primary
    diagnostics = prediction_diagnostics(s,ref,online.MODEL,predictions) if confirm else ([],{})
    return dict(id=sid,seed=s["seed"],beds=len(s["zones"]),group=group,stats=stats,
                examples=diagnostics[0],errors=diagnostics[1],replayed=bool(diff or s["seed"]%100==1),
                action_differences={n:sum(a!=b for a,b in zip(primary,data["arms"][n]["assignments"],strict=True))
                                    for n in cfg["variants"]})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage",choices=("development","confirmation"))
    parser.add_argument("--workers",type=int,default=9)
    args = parser.parse_args()
    start = perf_counter()
    confirm = args.stage=="confirmation"
    source = OUT/(args.stage+".jsonl")
    header,raw = read(source)
    cfg = load(OUT/"protocol.json")
    if confirm:
        _,head,items = independent()
        assert head==header
        assert all(raw[sid]["scenario_sha256"]==head["inputs"][sid] and group==raw[sid]["group"]
                   and set(raw[sid]["arms"])==set(cfg["variants"]) for sid,s,group in items)
        todo = [(sid,s,group,raw[sid]["reference"]) for sid,s,group in items]
    else:
        assert cfg["development"][source.name]==sha(source)
        assert all(sha(HERE/n)==h for n,h in header["source"].items())
        todo = [(sid,s,"main" if s["layout"]=="equal" else "proportional",ref)
                for sid,s,ref in development()]
    assert len(todo)==len(raw)==len({r[0] for r in todo})
    results = []
    with ProcessPoolExecutor(max_workers=args.workers,initializer=init) as pool:
        jobs = [pool.submit(check,sid,s,g,ref,raw[sid],cfg,confirm) for sid,s,g,ref in todo]
        for job in as_completed(jobs):
            results.append(job.result())
            if len(results)%16==0:
                print(args.stage,len(results),round(perf_counter()-start,1),flush=True)
    output = dict(stage=args.stage,verified=sha(source),protocol=sha(OUT/"protocol.json"),
                  verifier=sha(Path(__file__)),audit=sha(HERE/"audit_ward_policy.py"),
                  trajectories=sum(len(x["stats"]) for x in results),rows=sorted(results,key=lambda x:x["id"]))
    path = OUT/(args.stage+"_audit.json")
    path.write_text(json.dumps(output,separators=(",",":"),allow_nan=False),encoding="utf8")
    print(args.stage,len(results),output["trajectories"],"verified",flush=True)


if __name__=="__main__":
    main()

