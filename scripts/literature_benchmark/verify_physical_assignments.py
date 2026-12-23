"""Independent physical-bed assignment certificates, using SciPy, no CP-SAT."""
from __future__ import annotations

from collections import Counter
import argparse
import json
from pathlib import Path

import numpy as np
from scipy.optimize import linear_sum_assignment


OUT = Path(__file__).resolve().parents[3]/"output"/"icu_stability_benchmark"


def certify(rows,zones,previous,move_limit):
    """Unconstrained movement reference. If within M, proves constrained optimum."""
    B = len(zones)
    beds = np.array(sorted(zones),dtype=np.int64)
    labels = np.array([zones[b] for b in beds])
    ids = [p for p,_,_ in rows]
    old = np.array([previous.get(p,-1) for p in ids],dtype=np.int64)
    weights = np.array([100 if p in previous else score for p,score,_ in rows],dtype=np.int64)
    mismatch = np.array([g for _,_,g in rows],dtype=str)[:,None]!=labels
    moves = (old[:,None]!=beds)&(old[:,None]!=-1)
    cost = (-weights[:,None]*(B+1)+mismatch)*(B+1)+moves
    selected,assigned = linear_sum_assignment(cost)
    assert set(previous)<={ids[k] for k in selected}
    m = int(moves[selected,assigned].sum())
    if m>move_limit:
        return None
    raw = sum(1000+100*rows[k][1] for k in selected)
    return raw,int(mismatch[selected,assigned].sum()),m


def check(path, methods):
    data = json.loads(path.read_text(encoding="utf-8"))
    scenarios = {i["id"]:i["scenario"] for i in data["scenarios"]}
    audit = {name:Counter() for name in methods}
    unresolved = {name:[] for name in methods}
    for run in data["runs"]:
        if run["method"] not in methods:
            continue
        c = audit[run["method"]]
        s = scenarios[run["scenario"]]
        zones = {int(b):g for b,g in s["zones"].items()}
        previous = dict(s["initial"])
        admitted = set(previous)
        for step in run["trace"]:
            t = step["t"]
            previous = {p:b for p,b in previous.items() if p not in step["departures"]}
            rows = [(p,v["scores"][min(max(0,t-v["arrival"]),len(v["scores"])-1)],v["zone"])
                    for p,v in s["patients"].items() if p in previous or (p not in admitted and not v["incumbent"] and v["arrival"]<=t)]
            a = step["guard"]
            c["steps"] += 1
            assert a is not None
            reference = certify(rows,zones,previous,s["move_budget"])
            if reference is None:
                c["unconstrained_over_budget"] += 1
                unresolved[run["method"]].append(dict(scenario=run["scenario"],t=t))
            else:
                raw,dstar,mstar = reference
                assert raw==step["f"][1] and dstar==a["minimum_mismatch"]
                actual = step["f"][5]
                if a["regret"]>0:
                    assert actual<mstar
                    c["positive_regret_fewer_moves"] += 1
                else:
                    assert actual==mstar
                    c["zero_regret_equal_moves"] += 1
                c["fully_certified"] += 1
            admitted.update(step["new"])
            previous = step["assignment"]
    return {name:dict(v,over_budget_states=unresolved[name]) for name,v in audit.items()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--include-pressure",action="store_true")
    args = parser.parse_args()
    result = {stage:check(OUT/f"{stage}.json",["budget_010"]) for stage in ("held_out","robustness")}
    if args.include_pressure:
        result["pressure_development"] = check(OUT/"pressure_development.json",["pressure_queue","pressure_90"])
        result["pressure_exploratory"] = check(OUT/"pressure_exploratory.json",["pressure_queue","pressure_90"])
    answer = dict(status="passed",method="independent physical-bed rectangular assignment, integer lexicographic scalarization; ignoring movement limit only certifies if reference lies within M",stages=result)
    (OUT/"physical_assignment_validation.json").write_text(json.dumps(answer,indent=2),encoding="utf-8")
    print(json.dumps(answer,indent=2))


if __name__=="__main__":
    main()
