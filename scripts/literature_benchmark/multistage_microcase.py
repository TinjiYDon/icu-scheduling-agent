"""Exact observed-history tree on small synthetic cases, not a clinical benchmark.

The existing pressure policy is the myopic comparator. A new finite-horizon
policy uses the efficient (mismatch, movement) frontier at each observed node.
Latent service durations can change observed departures only after admission.
The same observation history in different worlds must have the same action.
"""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from itertools import combinations, permutations, product
from math import ceil
from pathlib import Path
import json

from evaluation import check_assignment, state_rows
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig, priority_cutoff


CONFIG = GuardConfig(regret_bp=100, instant_cap_bp=250)
OUT = Path(__file__).resolve().parents[3] / "output" / "icu_multistage_research"
# Cost order: weighted waiting (in thousandths of hour), number of moves,
# mismatch patient-periods, forecast cost (only a tie-break).
METRICS = ("weighted_wait_thousandths_h", "moves", "mismatch_periods", "forecast_tie_cost")


def patient(pid, pref, rank, duration, *, arrival=0, score=1, scores=None, old=False, estimate=3):
    return dict(pid=pid, zone=pref, rank=rank, service_steps=duration, arrival=arrival,
                scores=scores or [score]*3, incumbent=old, estimate=estimate)


def world(name, probability, patients):
    return dict(name=name, probability=Fraction(probability), patients={p["pid"]:p for p in patients})


def cases():
    pressure = dict(A=20, B=0, C=200)
    ward_cases = []
    for pref, probability in (("B","4/5"),("C","1/5")):
        patients = [patient("I","A",1,2,old=True),patient("X","A",2,2)]
        patients.extend(patient(f"N{j}",pref,2+j,1,arrival=1,score=4-j) for j in (1,2))
        ward_cases.append(world(pref,probability,patients))
    ward = dict(name="future_ward_pressure",zones={1:"A",2:"B",3:"C"},pressure=pressure,
                initial={"I":1},occupied=0,loss=0,M=1,H=3,worlds=ward_cases)

    budget_worlds = []
    for name, prob, duration in (("X_leaves","4/5",1),("X_remains","1/5",2)):
        pats = [patient("X","A",1,duration,old=True),patient("H","C",2,3,old=True),
                patient("Y","C",3,2,old=True),patient("Z","D",4,2,old=True)]
        budget_worlds.append(world(name,prob,pats))
    budget = dict(name="intertemporal_budget",zones={i+1:g for i,g in enumerate("ABCDE")},
                  pressure={g:100 for g in "ABCDE"},initial={"X":2,"H":3,"Y":4,"Z":5},
                  occupied=96,loss=0,M=2,H=3,worlds=budget_worlds)

    waiting_worlds = []
    for (da,pa),(db,pb),score in product(((1,Fraction(1,5)),(2,Fraction(4,5))),
                                         ((1,Fraction(4,5)),(2,Fraction(1,5))),(0,4)):
        pats = [patient("A","A",1,da,arrival=-1,scores=[2,1,1],estimate=2),
                patient("B","A",2,db,estimate=2),patient("N","A",3,3,arrival=1,score=score)]
        waiting_worlds.append(world(f"A{da}_B{db}_N{score}",pa*pb*Fraction(1,2),pats))
    wait = dict(name="hidden_duration_waiting",zones={1:"A"},pressure={"A":100},
                initial={},occupied=0,loss=0,M=0,H=2,worlds=waiting_worlds)

    severity_worlds=[]
    for da,db,(next_b,pb),score in product((1,2),(1,2),((1,Fraction(1,5)),(6,Fraction(4,5))),(0,3)):
        pats=[patient("A","A",1,da,arrival=-1,scores=[2,1,1],estimate=2),
              patient("B","A",2,db,arrival=-1,scores=[0,1,next_b],estimate=2),
              patient("N","A",3,3,arrival=1,score=score)]
        severity_worlds.append(world(f"A{da}_B{db}_Bscore{next_b}_N{score}",pb*Fraction(1,8),pats))
    severity=dict(name="future_score_progression",zones={1:"A"},pressure={"A":100},
                  initial={},occupied=0,loss=0,M=0,H=2,worlds=severity_worlds)

    signal_worlds=[]
    for signal,pref in product((0,1),("B","C")):
        likely=(signal==0 and pref=="B") or (signal==1 and pref=="C")
        probability=Fraction(1,2)*(Fraction(4,5) if likely else Fraction(1,5))
        pats=[patient("I","A",1,4,old=True),patient("X","A",2,3,arrival=1,score=signal)]
        pats.extend(patient(f"N{j}",pref,2+j,2,arrival=2,score=4-j) for j in (1,2))
        signal_worlds.append(world(f"signal{signal}_{pref}",probability,pats))
    signal=dict(name="three_stage_observed_signal",zones={1:"A",2:"B",3:"C"},pressure=pressure,
                initial={"I":1},occupied=0,loss=0,M=1,H=3,worlds=signal_worlds)
    return (ward,budget,wait,severity,signal)


def observations(case, worlds, t, previous, admitted):
    """A child node branches only on departures and visible row values, not latent LOS."""
    branches = defaultdict(list)
    values = {}
    for w in worlds:
        patients = w["patients"]
        surviving = {p:b for p,b in previous.items() if admitted[p]+patients[p]["service_steps"]>t}
        rows = state_rows(w,t,surviving,admitted)
        # Register initial score (visible on arrival), used by the conditional LOS law.
        for r in rows:
            r["initial_score"] = patients[r["pid"]]["scores"][0]
        key = (tuple(sorted(surviving.items())),tuple(tuple(sorted(r.items())) for r in rows))
        branches[key].append(w)
        values[key] = (rows,surviving)
    assert sum(len(group) for group in branches.values())==len(worlds)
    return [(values[key][0],values[key][1],group) for key,group in branches.items()]


def enumerate_frontier(case, rows, previous, occupied, loss):
    """Enumerate concrete-bed assignments and keep every representative at efficient points."""
    zones,M = case["zones"],case["M"]
    k,required,eligible,best = priority_cutoff(rows,zones,previous)
    by_id = {r["pid"]:r for r in rows}
    n = min(len(rows),len(zones))
    actions = []
    for tie in combinations(sorted(eligible-required),k-len(required)):
        people = sorted(set(previous)|required|set(tie))
        for beds in permutations(sorted(zones),n):
            plan = dict(zip(people,beds))
            if sum(plan[p]!=b for p,b in previous.items())>M:
                continue
            f = check_assignment(rows,zones,previous,M,plan)
            assert f[1]==best
            exposure = sum(max(1,by_id[p]["remaining_est_steps"])*(100+case["pressure"][zones[b]])
                           for p,b in plan.items() if by_id[p]["zone"]!=zones[b])
            actions.append(dict(assignment=plan,D=f[4],R=f[5],H=exposure))
    dstar = min(a["D"] for a in actions)
    d0 = min(a["D"] for a in actions if a["R"]==0)
    allowance = 0 if len(rows)>len(zones) else min((occupied+n)//100-loss,ceil(n/40))
    bound = min(d0-dstar,allowance)
    assert bound>=0
    frontier = []
    r_prev = None
    for e in range(bound+1):
        best_r = min(a["R"] for a in actions if a["D"]<=dstar+e)
        if e==0 or best_r<r_prev:
            frontier.extend({**a,"regret":e} for a in actions if a["D"]==dstar+e and a["R"]==best_r)
        r_prev=best_r
    guard=dict(n=n,Dstar=dstar,Dlocked=d0,allowance=allowance,credit=occupied-100*loss)
    # Independent reference verification with the actual current exact implementation.
    baseline=PressureGuardedPolicy(CONFIG,case["pressure"],"pressure_queue")
    baseline.total_occupied,baseline.total_regret=occupied,loss
    reference=baseline(rows,zones,previous,M)
    ref=next(a for a in frontier if a["assignment"]==reference)
    assert (baseline.last_audit["minimum_mismatch"],baseline.last_audit["locked_mismatch"])==(dstar,d0)
    assert (ref["R"],ref["D"],ref["H"])==min((a["R"],a["D"],a["H"]) for a in frontier)
    return frontier,ref,guard


def expected(case, worlds, t, previous, admitted, occupied, loss, mode):
    if t==case["H"]:
        return (Fraction(0),)*len(METRICS),[]
    value=[Fraction(0) for _ in METRICS]; decisions=[]
    total=sum(w["probability"] for w in worlds)
    for rows,surviving,group in observations(case,worlds,t,previous,admitted):
        frontier,ref,guard=enumerate_frontier(case,rows,surviving,occupied,loss)
        chosen=None
        for a in (frontier if mode=="dynamic" else [ref]):
            plan=a["assignment"]
            new=set(plan)-set(surviving)
            assert not new&admitted.keys()
            next_admitted={**admitted,**{p:t for p in new}}
            q=sum(2*r["W"] for r in rows if r["pid"] not in plan)
            immediate=(q,a["R"],a["D"],a["H"])
            child,child_decisions=expected(case,group,t+1,plan,next_admitted,occupied+guard["n"],loss+a["regret"],mode)
            cost=tuple(i+j for i,j in zip(immediate,child))
            key=(cost,plan!=ref["assignment"],tuple(sorted(plan.items())))
            if chosen is None or key<chosen[0]:
                chosen=(key,a,cost,child_decisions,immediate)
        _,a,cost,child_decisions,immediate=chosen
        weight=sum(w["probability"] for w in group)/total
        value=[v+weight*c for v,c in zip(value,cost)]
        credit_after=guard["credit"]+guard["n"]-100*a["regret"]
        assert credit_after>=0 and (a["regret"]==0 or len(rows)<=len(case["zones"]))
        decisions.append(dict(t=t,worlds=[w["name"] for w in group],assignment=a["assignment"],
                              reference=ref["assignment"],R=a["R"],D=a["D"],regret=a["regret"],
                              credit_after=credit_after,waiting_thousandths_h=immediate[0],**guard))
        decisions.extend(child_decisions)
    return tuple(value), decisions


def solve(case, mode, clairvoyant=False):
    start=(0,case["initial"],{p:0 for p in case["initial"]},case["occupied"],case["loss"])
    groups=[[w] for w in case["worlds"]] if clairvoyant else [case["worlds"]]
    totals=[Fraction(0) for _ in METRICS];choices=[]
    for group in groups:
        v,trace=expected(case,group,*start,mode)
        prob=sum(w["probability"] for w in group)
        totals=[x+prob*y for x,y in zip(totals,v)];choices.extend(trace)
    values={k:float(v) for k,v in zip(METRICS,totals)}
    values["weighted_wait_total_h"]=values.pop("weighted_wait_thousandths_h")/1000
    if not clairvoyant:
        roots=[d for d in choices if d["t"]==0]
        assert len(roots)==1 and len(roots[0]["worlds"])==len(case["worlds"])
    return dict(expected=values,trace=choices)


def main():
    results=[]
    for case in cases():
        assert sum(w["probability"] for w in case["worlds"])==1
        initial_obs=observations(case,case["worlds"],0,case["initial"],{p:0 for p in case["initial"]})
        assert len(initial_obs)==1,"Root leaked future information"
        baseline=solve(case,"myopic")
        adaptive=solve(case,"dynamic")
        oracle=solve(case,"dynamic",clairvoyant=True)
        values=lambda r:tuple(r["expected"][k] for k in ("weighted_wait_total_h","moves","mismatch_periods","forecast_tie_cost"))
        assert values(oracle)<=values(adaptive)<=values(baseline)
        reversed_worlds=solve({**case,"worlds":list(reversed(case["worlds"]))},"dynamic")
        assert values(adaptive)==values(reversed_worlds)
        assert adaptive["trace"][0]["assignment"]==reversed_worlds["trace"][0]["assignment"]
        one_step={**case,"H":1}
        short_myopic,short_dynamic=solve(one_step,"myopic"),solve(one_step,"dynamic")
        assert values(short_myopic)==values(short_dynamic)
        assert short_myopic["trace"][0]["assignment"]==short_dynamic["trace"][0]["assignment"]
        results.append(dict(name=case["name"],horizon=case["H"],description="Synthetic finite distribution; expected totals, not clinical evidence.",
                            worlds=[{**w,"probability":str(w["probability"])} for w in case["worlds"]],
                            initial=case["initial"],zones=case["zones"],pressure=case["pressure"],
                            initial_occupied=case["occupied"],initial_regret=case["loss"],max_moves=case["M"],
                            myopic=baseline,observed_history=adaptive,clairvoyant_lower_bound=oracle,
                            checks=dict(root_shared_observation=True,one_step_recovers_myopic=True,reverse_world_order=True)))
        print(case["name"],"myopic",baseline["expected"],"observed history",adaptive["expected"],"clairvoyant",oracle["expected"],flush=True)
    OUT.mkdir(exist_ok=True,parents=True)
    (OUT/"microcases.json").write_text(json.dumps(results,indent=2,ensure_ascii=False),encoding="utf-8")


if __name__=="__main__":
    main()
