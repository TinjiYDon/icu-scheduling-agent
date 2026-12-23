"""Post-hoc feasibility analysis. No actions are supplied to an evaluated policy."""
from collections import Counter,defaultdict
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path

import numpy as np
from scipy.optimize import linear_sum_assignment

from analyze_ward_competition import discrimination
from evaluation import state_rows
from joint_window_model import solve,ARMS
from run_joint_windows import materialize,metrics
from run_joint_confirmation import read
from run_ward_confirmation import independent
from stability_model import locked_min_mismatch,priority_cutoff
from ward_competition_data import OUT,load,sha


def can_choose(matrix,seats,observed,person,limit):
    changed = matrix.copy()
    changed[person,np.array(seats)==observed] = np.inf
    try:
        i,j = linear_sum_assignment(changed)
    except ValueError:
        return False
    return bool(len(i)==len(changed) and changed[i,j].sum()<=limit)


def locks(s,plans):
    old = s["initial"]
    admitted = dict.fromkeys(old,0)
    z = s["zones"]
    excess = []
    for t,a in enumerate(plans):
        prev = {p:b for p,b in old.items() if p in a}
        rows = state_rows(s,t,prev,admitted)
        k,required,eligible,_ = priority_cutoff(rows,z,prev)
        minimum = locked_min_mismatch(rows,z,prev,k,required,eligible)
        actual = sum(z[b]!=s["patients"][p]["zone"] for p,b in a.items())
        if actual>minimum:
            excess.append(actual-minimum)
        admitted.update({p:t for p in a.keys()-prev.keys()})
        old = a
    return excess


def task(arg):
    sid,s,group,ref,chosen,observations = arg
    zones = s["zones"]
    patients = s["patients"]
    previous = s["initial"]
    examples = iter(observations)
    tagged = []
    for tick,a in enumerate(ref[:48]):
        matched = {p:zones[b] for p,b in a.items() if zones[b]==patients[p]["zone"]}
        wrong = [p for p in a if p not in matched]
        seats = list((Counter(zones.values())-Counter(matched.values())).elements())
        matrix = np.array([[np.inf if patients[p]["zone"]==g else
                            int(p in previous and zones[previous[p]]!=g) for g in seats] for p in wrong],dtype=float)
        ceiling = sum(p in previous and previous[p]!=a[p] for p in wrong)
        for i,p in enumerate(wrong):
            g = zones[a[p]]
            if p in previous and zones[previous[p]]==g:
                continue
            record = next(examples)
            assert record[0]==(p in previous)
            truth = "none"
            for follow in ref[tick+1:tick+13]:
                if p not in follow:
                    break
                if zones[follow[p]]!=g:
                    truth = "return" if zones[follow[p]]==patients[p]["zone"] else "lateral"
                    break
            assert record[1]==truth
            tagged.append((g,can_choose(matrix,seats,g,i,ceiling),record))
        previous = a
    assert next(examples,None) is None
    trace = materialize(s,ref)
    answer = solve(s,trace,ARMS["fixed"],seconds=35,fair=True)
    assert answer["status"]=="OPTIMAL" and answer["cost"]==answer["cost_bound"]
    oldref = oldalt = s["initial"]
    for a,b in zip(ref,answer["assignments"],strict=True):
        assert a.keys()==b.keys()
        for p in a:
            assert (zones[a[p]]==patients[p]["zone"])==(zones[b[p]]==patients[p]["zone"])
            if p in oldalt and oldalt[p]!=b[p]:
                assert oldref[p]!=a[p]
        oldref,oldalt = a,b
    objective = metrics(s,materialize(s,answer["assignments"]))
    assert objective["moves"]==answer["moves"]
    return dict(group=group,id=sid,tagged=tagged,online_lock_gap=locks(s,chosen),
                offline_lock_gap=locks(s,answer["assignments"]),
                optimum=objective["moves"],rate=objective["moves_per_100_patient_days"])


def main():
    cfg,header,items = independent()
    head,source = read(OUT/"confirmation.jsonl")
    assert head==header
    audit = load(OUT/"confirmation_audit.json")
    assert audit["verified"]==sha(OUT/"confirmation.jsonl")
    data = {r["id"]:r for r in audit["rows"]}
    tasks = [(sid,s,g,source[sid]["reference"],source[sid]["arms"][cfg["primary"]]["assignments"],
             data[sid]["examples"]) for sid,s,g in items]
    with ProcessPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(task,tasks))
    out = {}
    for group in cfg["groups"]:
        records = [v for v in results if v["group"]==group]
        categories = defaultdict(list)
        for v in records:
            for g,possible,example in v["tagged"]:
                categories[g].append(example)
                categories["changeable" if possible else "fixed"].append(example)
                if not example[0]:
                    categories["choice_first" if possible else "fixed_first"].append(example)
        rate = np.mean([v["rate"] for v in records])
        base = np.mean([source[v["id"]]["base"]["moves_per_100_patient_days"] for v in records])
        out[group] = dict(examples={k:discrimination(v) for k,v in categories.items()},
                          offline_total=sum(v["optimum"] for v in records),offline_gain=1-rate/base,
                          offline_lock_gap=[d for v in records for d in v["offline_lock_gap"]],
                          online_lock_gap=[d for v in records for d in v["online_lock_gap"]])
        print(group,out[group]["offline_total"],out[group]["offline_gain"],
              out[group]["examples"].get("changeable"),out[group]["online_lock_gap"],flush=True)
    result = dict(posthoc=True,source=sha(OUT/"confirmation_audit.json"),code=sha(Path(__file__)),groups=out)
    (OUT/"choice_diagnostic.json").write_text(json.dumps(result,indent=2),encoding="utf8")


if __name__=="__main__":
    main()

