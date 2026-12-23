"""Same one-process forecast loop with three waiting solvers on an extra episode."""
from collections import Counter
import csv
from itertools import permutations
import json
from time import perf_counter

import benchmark_certified_speed as b
from benchmark_dual_speed import OUT
from certified_policy import bind
from certified_waiting import certified_improve
from dual_policy import DualPolicy, factory, forecast_batch
from dual_waiting import improve
from multistage_policy import one_period
from waiting_model_test import patient


def check_zero_loss():
    # Strict tie can select an expensive bed occupant; a cheaper same-grade
    # identity changes C but not the nine leaf metrics.
    events = Counter()
    rows = [patient(p,"A",2,1) for p in ("a","b")]
    zones = {0:"A"}
    ref = factory(Counter())({},0,0,0,0)(rows,zones,{},0)
    for r in rows:
        if r["pid"] in ref:
            r["waiting_cost"] = 100
    a = factory(events)({},0,0,0,0)
    leaf = factory(events,True)({},0,0,0,0)
    x,y = [p(rows,zones,{},0) for p in (a,leaf)]
    if not (x!=y and y==ref and a.last_audit["loss_cap"]==0 and
            events["terminal_fixed"]==1 and one_period(rows,zones,{},x,{})==one_period(rows,zones,{},y,{})):
        raise AssertionError("Terminal zero-loss projection")
    return dict(metrics_equal=True,different_leaf_witness=True,action_cost=a.last_audit["waiting_cost"],
                projected_witness_cost=leaf.last_audit["waiting_cost"])


def legacy(*args,terminal,counts):
    plan = certified_improve(*args)
    counts["legacy_"+args[-1]["certificate"]] += 1
    return plan


def no_leaf(*args,terminal,counts):
    return improve(*args,terminal=False,counts=counts)


def variant(fn):
    # Use identical candidate generation, root, observation cache, and path order.
    group = bind(forecast_batch, factory=bind(factory,improve=fn))
    class Arm(DualPolicy):
        evaluate_paths = bind(DualPolicy.evaluate_paths,forecast_batch=group)
    return Arm


def run_all(s,steps):
    args = b.CFG,b.pressure_for(s,b.online.DESIGN),b.online.DESIGN,b.online.MODEL,b.online.WAIT,s["seed"],s["los_knots"]
    arms = [cls(*args) for cls in (variant(legacy),variant(no_leaf),DualPolicy)]
    names = ("control","dual_only","full")
    orders = list(permutations(range(3)))
    plan = s["initial"]
    entered = {p:0 for p in plan}
    history = []
    records = []
    for t in range(steps):
        prev = {p:i for p,i in plan.items() if entered[p]+s["patients"][p]["service_steps"]>t}
        rows = b.state_rows(s,t,prev,entered)
        b.visible_features(rows,s["patients"],b.online.DESIGN,entered,prev,t)
        b.visible_los(rows,s["patients"])
        history.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        plans = {}
        data = dict(tick=t,order="".join(map(str,orders[t%6])))
        for j in orders[t%6]:
            start = perf_counter()
            plans[j] = arms[j].decide(rows,s["zones"],prev,s["move_budget"],entered,t,history)
            data[names[j]] = perf_counter()-start
        plan = plans[0]
        for j in (1,2):
            if (plans[j]!=plan or b.normalized(arms[0].last_audit)!=b.normalized(arms[j].last_audit)
                    or b.normalized(arms[0].last_stats)!=b.normalized(arms[j].last_stats)):
                raise AssertionError("Ablation mismatch")
        entered.update({p:t for p in plan.keys()-prev.keys()})
        records.append(dict(data,same=1))
    return records,{name:dict(p.certificates) for name,p in zip(names,arms)}


def main():
    test = check_zero_loss()
    b.online.init()
    run_all(b.stress(40,10,"equal"),6)
    s = b.stress(160,24007731,"equal")
    rows,stats = run_all(s,60)
    totals = {k:sum(r[k] for r in rows) for k in ("control","dual_only","full")}
    result = dict(seed=s["seed"],beds=160,layout="equal",sha256=b.scenario_digest(s),source=b.sha(b.HERE/"ablate_dual.py"),
                  times=totals,events=stats,n=len(rows),zero_loss_check=test)
    path = OUT/"ablation"
    path.mkdir(exist_ok=False,parents=True)
    with (path/"paired.csv").open("x",encoding="utf-8",newline="") as stream:
        writer = csv.DictWriter(stream,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (path/"summary.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    print(totals,test)


if __name__=="__main__":
    main()

