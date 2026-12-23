"""Recompute the shadow online, then compare with archived paired replays."""
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from time import perf_counter

from clinical_los_policy import visible_los
from evaluation import state_rows
from live_recourse import LiveRecourse
from multistage_policy import visible_features
from recourse_archive import BASE, OUT, archived, load, sha
from recoverable_recourse import Recoverable
from run_coupled_recourse import DESIGN, RECOVER, WARD, pressure_for
from ward_recourse import WardRecourse
import run_proactive_refinement as training


def records():
    chosen={}
    for name in ("final_hold","final_flow"):
        with (OUT/(name+".jsonl")).open() as file:
            next(file)
            for line in file:
                item=json.loads(line)
                for method,r in item["runs"].items():
                    if method=="protect" or method in WARD:
                        chosen.setdefault(item["id"],{})[method]=[a["assignment"] for a in r["trace"]]
    for stage in ("confirmation","capacity_sensitivity"):
        for sid,s,r in archived(stage):
            yield sid,s,[a["assignment"] for a in r[BASE]["trace"]],chosen[sid]


def check(arg):
    sid,s,ref,arms=arg
    wait=training.first.old.WAIT_FORECAST or load(training.first.old.DEV.parent/"protocol.json")["forecast"]
    rules={k:(Recoverable,RECOVER[k]) if k in RECOVER else (WardRecourse,WARD[k]) for k in arms}
    live=LiveRecourse(s["initial"],s["los_knots"],s["seed"],DESIGN,pressure_for(s,DESIGN),training.MODEL,wait,rules)
    for tick in range(s["horizon"]):
        before={p:b for p,b in live.baseline.items() if live.admitted[p]+s["patients"][p]["service_steps"]>tick}
        rows=state_rows(s,tick,before,live.admitted)
        visible_features(rows,s["patients"],DESIGN,live.admitted,before,tick)
        visible_los(rows,s["patients"])
        real,plans=live.decide(rows,s["zones"],s["move_budget"])
        if real!=ref[tick] or any(plans[k]!=r[tick] for k,r in arms.items()):
            raise AssertionError((sid,tick,"live differs",real==ref[tick]))
    return sid,len(arms),len(ref)


if __name__=="__main__":
    start=perf_counter()
    with ProcessPoolExecutor(max_workers=10,initializer=training.init_worker) as pool:
        result=[]
        for x in pool.map(check,records()):
            result.append(x)
            if len(result)%16==0:
                print(len(result),round(perf_counter()-start,1),flush=True)
    counts=dict(scenarios=len(result),reference_steps=sum(t for _,_,t in result),
                candidate_steps=sum(n*t for _,n,t in result),files={n:sha(OUT/(n+".jsonl")) for n in ("final_hold","final_flow")},
                sources={n:sha(Path(__file__).with_name(n+".py")) for n in ("live_recourse","verify_live_recourse")})
    print(counts)
    (OUT/"live_validation.json").write_text(json.dumps(dict(counts,records=result),indent=2))

