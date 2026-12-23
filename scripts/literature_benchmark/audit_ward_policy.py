"""Reconstruct decision-time safeguards, patient episodes and placement diagnostics."""
from collections import Counter
import numpy as np

from clinical_los_policy import conditional_release,visible_los
from evaluation import score_at,state_rows
from multistage_policy import visible_features
from multistage_policy_v2 import severe
from pressure_exact import PressureGuardedPolicy
from run_joint_online import DESIGN
from run_joint_windows import materialize,metrics
from run_stability_benchmark import pressure_for
from stability_model import GuardConfig
from ward_competition import future_slots
from ward_return_policy import OPTIONS


def exposure(s,plans):
    zones = s["zones"]
    patients = s["patients"]
    prev = s["initial"]
    moves = Counter()
    bad = Counter()
    admissions = {}
    tally = Counter()
    for t,a in enumerate(plans):
        for p,b in a.items():
            row = patients[p]
            admissions.setdefault(p,t)
            wrong = zones[b]!=row["zone"]
            bad[p] += int(wrong)
            if p in prev and prev[p]!=b:
                assert zones[prev[p]]!=zones[b] and zones[prev[p]]!=row["zone"]
                moves[p] += 1
                tally["lateral" if wrong else "home"] += 1
                tally["repeated_moves"] += moves[p]>1
                tally["high_moves"] += score_at(row,t)>=4
                tally["ordinary_moves"] += max(score_at(row,t),row["scores"][0])<4
        prev = a
    return admissions,moves,bad,tally


def inspect_plan(s,ref,plans,baseline,cached):
    trace = materialize(s,plans)
    zones = s["zones"]
    patients = s["patients"]
    prev = s["initial"]
    admitted = {p:0 for p in prev}
    prior_admits,prior_moves,prior_bad,_ = baseline
    observed,moves,bad,counts = exposure(s,plans)
    assert prior_admits==observed
    counts.update(requests=sum(not p["incumbent"] for p in patients.values()),
                  more_moves=sum(moves[p]>prior_moves[p] for p in observed),
                  less_moves=sum(moves[p]<prior_moves[p] for p in observed),
                  extra_moves=sum((moves-prior_moves).values()),
                  extra_mismatch_hours=2*sum((bad-prior_bad).values()),
                  more_mismatch=sum(bad[p]>prior_bad[p] for p in observed))
    pressure = pressure_for(s,DESIGN)
    total = regret = loss = ordinary = 0
    for t,(event,reference) in enumerate(zip(trace,ref,strict=True)):
        plan = event["assignment"]
        before = {p:b for p,b in prev.items() if p not in event["departures"]}
        assert plan.keys()==reference.keys()
        counts["different_wards"] += sum(zones[plan[p]]!=zones[reference[p]] for p in plan)
        for p,b in plan.items():
            target = patients[p]["zone"]
            if (zones[b]==target)!=(zones[reference[p]]==target):
                counts["match_status_changes"] += 1
                if zones[b]!=target and max(patients[p]["scores"][0],score_at(patients[p],t))>=4:
                    counts["protected_match_losses"] += 1
        key = (t,regret,tuple(sorted(before.items())))
        if key not in cached:
            rows = state_rows(s,t,before,admitted)
            visible_features(rows,patients,DESIGN,admitted,before,t)
            policy = PressureGuardedPolicy(GuardConfig(regret_bp=100),pressure,"pressure_queue")
            policy.total_occupied,policy.total_regret = total,regret
            exact = policy(rows,zones,before,s["move_budget"])
            audit = policy.last_audit
            by = {r["pid"]:r for r in rows}
            new = set(event["new"])
            strict_high = {p for p in exact.keys()-before.keys() if severe(by[p])}
            actual_high = {p for p in new if severe(by[p])}
            assert all(by[p]["score"]<=min((by[i]["score"] for i in new),default=13)
                       or by[p]["wait_steps"]<6 or severe(by[p]) for p in by.keys()-plan.keys())
            diff = audit["priority_optimum"]-event["f"][1]
            assert diff in (0,100)
            if diff:
                assert all(by[p]["score"]<4 for p in by.keys()-plan.keys())
            cached[key] = audit,int(strict_high!=actual_high),len(new-actual_high),diff//100
        audit,ties,low,delta = cached[key]
        counts["same_state_ties"] += ties
        ordinary += low
        loss += delta
        assert loss<=ordinary//4
        total += len(plan)
        miss = event["f"][4]
        regret += max(0,miss-audit["minimum_mismatch"])
        counts["locked_excess"] += miss>audit["locked_mismatch"]
        counts["allowance_excess"] += miss>audit["minimum_mismatch"]+audit["allowance"]
        counts["cumulative_excess"] += regret>total//100
        admitted.update({p:t for p in event["new"]})
        prev = plan
    values = metrics(s,trace)
    assert values["moves"]==sum(moves.values())
    return values,dict(counts)


def prediction_diagnostics(s,reference,forecast,cache):
    """Compare the two frozen ranking scores on the SAME observed baseline choices.

    All placement records have the full 12-decision follow-up. A competing
    discharge or return ends the interval at risk for a lateral move.
    """
    cfg = OPTIONS["guarded_status"]
    prev = s["initial"]
    zones = s["zones"]
    caps = Counter(zones.values())
    pts = s["patients"]
    admitted = {p:0 for p in prev}
    arrivals = []
    history = Counter()
    examples = []
    errors = Counter()
    for t,plan in enumerate(reference):
        if t+cfg.horizon>=len(reference):
            break
        prev = {p:b for p,b in prev.items() if p in plan}
        rows = state_rows(s,t,prev,admitted)
        visible_features(rows,pts,DESIGN,admitted,prev,t)
        visible_los(rows,pts)
        by = {r["pid"]:r for r in rows}
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        target = {p:zones[b] for p,b in plan.items()}
        old = {p:zones[b] for p,b in prev.items()}
        key = t,cfg.paths,cfg.horizon
        if key not in cache:
            cache[key] = future_slots(by,target,admitted,t,arrivals,caps,s["los_knots"],forecast,s["seed"],cfg)
        free,_ = cache[key]
        ordinary_beds = caps-Counter(g for p,g in target.items() if g==by[p]["zone"])
        loads = Counter(g for p,g in old.items() if g!=by[p]["zone"])
        for h in (1,3,6,12):
            actual = caps-Counter(zones[b] for p,b in reference[t+h].items() if pts[p]["zone"]==zones[b])
            for g in caps:
                errors[f"future_{h}"] += abs(free[g][:,h-1].mean()-actual[g])
                errors[f"carry_{h}"] += abs(ordinary_beds[g]-actual[g])
                errors[f"count_{h}"] += 1
        for p,g in target.items():
            if by[p]["zone"]==g or old.get(p)==g:
                continue
            count = min(ordinary_beds[g],max(1,loads[g]+1))
            severity = np.maximum(0,count-free[g])/max(1,count)
            duration = t-admitted[p] if p in old else 0
            alive = 1-conditional_release(s["los_knots"],by[p]["clinical_cdf"],duration,np.arange(1,cfg.horizon+1))
            supply_score = float(severity.max(axis=1).mean())
            risk_score = float((severity*alive).max(axis=1).mean())
            outcome = "none"
            for later in reference[t+1:t+cfg.horizon+1]:
                if p not in later:
                    break
                if zones[later[p]]!=g:
                    outcome = "return" if zones[later[p]]==by[p]["zone"] else "lateral"
                    break
            examples.append((p in old,outcome,supply_score,risk_score))
        admitted.update({p:t for p in plan.keys()-prev.keys()})
        history.update(p for p in prev if prev[p]!=plan[p])
        prev = plan
    return examples,dict(errors)

