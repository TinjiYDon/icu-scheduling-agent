"""Compare original, certificate/bed lifting only, and full solver on two other seeds."""
import csv
from itertools import permutations
import json
from time import perf_counter

import benchmark_certified_speed as run
from certified_policy import CertifiedPolicy, CertifiedWaiting, bind, v2, ClinicalRosterPolicy


class NoReuse(CertifiedPolicy):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        factory = bind(v2.waiting_policy,WaitingPolicy=CertifiedWaiting)
        self._clinical = bind(ClinicalRosterPolicy.decide,waiting_policy=factory,
                              rollout=bind(v2.rollout,waiting_policy=factory))


def compare(sid,s,ref):
    extra = NoReuse(run.CFG,run.pressure_for(s,run.online.DESIGN),run.online.DESIGN,
                    run.online.MODEL,run.online.WAIT,s["seed"],s["los_knots"])
    labels = ("old","no_cache","new")
    orders = list(permutations(labels))

    def paired(solvers,inputs,reverse):
        tick = inputs[5]
        solve = dict(old=solvers[0],no_cache=extra.decide,new=solvers[1])
        plans,times = {},{}
        order = orders[tick%6]
        for name in order:
            start = perf_counter()
            plans[name] = solve[name](*inputs)
            times[name] = perf_counter()-start
        if not plans["old"]==plans["new"]==plans["no_cache"]:
            raise AssertionError("Different beds")
        old = solvers[0].__self__
        if (run.normalized(old.last_audit)!=run.normalized(extra.last_audit)
                or run.normalized(old.last_stats)!=run.normalized(extra.last_stats)
                or old.move_counts!=extra.move_counts):
            raise AssertionError("Different policy state")
        return plans["old"],dict(order="/".join(order),**times)

    return bind(run.episode,paired=paired)(sid,s,ref)


if __name__=="__main__":
    run.online.init()
    compare_warm = run.stress(40,10,"equal")
    run.episode("warm",compare_warm,steps=16)
    results = []
    path = run.OUTPUT/"ablation"
    path.mkdir(exist_ok=False)
    info = dict(source=run.sha(run.HERE/"ablate_certified_speed.py"),inputs={},times={})
    for sid,s,ref in run.development():
        if len(s["zones"])!=80 or s["seed"] not in (410703,420703):
            continue
        rows = compare(sid,s,ref)
        info["inputs"][sid] = run.scenario_digest(s)
        info["times"][sid] = {key:sum(r[key] for r in rows) for key in ("old","no_cache","new")}
        print(sid,info["times"][sid],flush=True)
        results.extend(rows)
    if len(results)!=120:
        raise AssertionError("Two full episodes expected")
    info["total"] = {key:sum(r[key] for r in results) for key in ("old","no_cache","new")}
    with (path/"paired.csv").open("w",encoding="utf-8",newline="") as stream:
        fields = list(dict.fromkeys(k for r in results for k in r))
        writer = csv.DictWriter(stream,fieldnames=fields,restval=0)
        writer.writeheader()
        writer.writerows(results)
    (path/"summary.json").write_text(json.dumps(info,indent=2),encoding="utf-8")
    print(info["total"])

