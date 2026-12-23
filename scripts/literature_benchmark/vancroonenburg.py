"""Reactive patient-to-room ILP from Vancroonenburg et al. (2016), and ICU adaptation.

The original paper models a hospital in days. This reproduction implements the
reactive model (author thesis, chapter 2, equations 2.12-2.21), not the
anticipatory model. A tiny subset of public instance 8 is used below; it is not
the complete instance or the authors' randomized dynamic experiment.
"""
from __future__ import annotations

import argparse
import itertools
import json
import random
import sys
from collections import Counter
from pathlib import Path

from ortools.sat.python import cp_model

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "case_study"))
from research_model import _assign_beds, _build, evaluate, validate


def _solver():
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = 10
    return solver


def reactive(active, rooms, t, previous, costs, allow_moves=True):
    """Expected-duration room assignment with per-period capacity and gender penalty.

    active contains only currently arrived/in-house patients and their available
    forecasts, not their future realized departure times. Costs use tenths of a
    penalty unit, following the original experiment's integer scaling.
    """
    model = cp_model.CpModel()
    x = {(p, r): model.new_bool_var(f"x_{p}_{r}") for p in active for r in rooms}
    ends = {p: max(t + 1, row["estimated_departure"]) for p, row in active.items()}
    gender_terms = []
    for p, row in active.items():
        model.add(sum(x[p, r] for r in rooms) == 1)
        if p in previous and not allow_moves:
            model.add(x[p, previous[p]] == 1)
        for r, room in rooms.items():
            if room["gender"] in ("M", "F") and room["gender"] != row["gender"]:
                model.add(x[p, r] == 0)
    for day in range(t, max(ends.values(), default=t)):
        present = [p for p in active if day < ends[p]]
        for r, room in rooms.items():
            model.add(sum(x[p, r] for p in present) <= room["capacity"])
            if room["gender"] == "D":
                conflict = model.new_int_var(0, room["capacity"], f"conflict_{r}_{day}")
                male = sum(x[p, r] for p in present if active[p]["gender"] == "M")
                female = sum(x[p, r] for p in present if active[p]["gender"] == "F")
                model.add_min_equality(conflict, [male, female])
                gender_terms.append(conflict)
    obj = sum(((ends[p] - t) * costs[p, r]
               + 110 * (p in previous and previous[p] != r)) * x[p, r]
              for p in active for r in rooms) + 50 * sum(gender_terms)
    model.minimize(obj)
    solver = _solver()
    status = solver.solve(model)
    if status != cp_model.OPTIMAL:
        raise RuntimeError(f"Reactive original model not proved: {solver.status_name(status)}")
    assignment = {p: r for (p, r), var in x.items() if solver.value(var)}
    actual = reactive_cost(active, rooms, t, previous, costs, assignment, allow_moves)
    if actual != solver.value(obj):
        raise AssertionError("Original reactive objective differs from independent evaluation")
    return assignment, actual


def reactive_cost(active, rooms, t, previous, costs, assignment, allow_moves=True):
    """Independent feasibility/goal recomputation. Return None if infeasible."""
    if set(active) != set(assignment):
        return None
    ends = {p: max(t + 1, active[p]["estimated_departure"]) for p in active}
    cost = 0
    for p, r in assignment.items():
        if r not in rooms:
            return None
        if rooms[r]["gender"] in ("M", "F") and rooms[r]["gender"] != active[p]["gender"]:
            return None
        moved = p in previous and previous[p] != r
        if moved and not allow_moves:
            return None
        cost += (ends[p] - t) * costs[p, r] + 110 * moved
    for day in range(t, max(ends.values(), default=t)):
        for r, room in rooms.items():
            patients = [p for p, target in assignment.items() if r == target and day < ends[p]]
            if len(patients) > room["capacity"]:
                return None
            if room["gender"] == "D":
                count = Counter(active[p]["gender"] for p in patients)
                cost += 50 * min(count["M"], count["F"])
    return cost


def icu_policy(rows, zones, previous, max_moves, transfer_cost_steps=132):
    """ICU adapter: protect max raw priority, then minimize estimated mismatch-time/cost.

    An original transfer penalty of 11 units vs one unit per day of mismatch is
    132 two-hour slots. This adapter uses binary ICU zone mismatch for the
    preference matrix; gender and original non-ICU equipment terms are absent.
    """
    rows = sorted(rows, key=lambda row: row["rank"])
    model, y, (f1, mismatch, moves) = _build(rows, zones, previous, max_moves)
    exposure = sum(row["remaining_est_steps"] * y[row["pid"], g]
                   for row in rows for g in sorted(set(zones.values())) if g != row["zone"])
    solver = _solver()
    for objective, maximize in [(f1, True), (exposure + transfer_cost_steps * moves, False),
                                (mismatch, False), (moves, False)]:
        if maximize:
            model.maximize(objective)
        else:
            model.minimize(objective)
        status = solver.solve(model)
        if status != cp_model.OPTIMAL:
            raise RuntimeError(f"Vancroonenburg ICU adapter not proved: {solver.status_name(status)}")
        model.add(objective == solver.value(objective))
    assignment = _assign_beds({p: g for (p, g), v in y.items() if solver.value(v)}, zones, previous)
    result = {"assignment": assignment, "f": evaluate(rows, zones, assignment, previous),
              "waiting": sorted({row["pid"] for row in rows} - set(assignment))}
    validate(rows, zones, result, previous, max_moves)
    return assignment


# Numeric subset from KU Leuven PAS public instance 8, rows 1-12 of the rooms
# table and selected patients with original arrival dates 0-3. Department 1
# allows all ages, so this excerpt can be modeled without an age penalty.
# Source: https://people.cs.kuleuven.be/~tony.wauters/wim.vancroonenburg/pas/testdata8.txt
ROOM_EXCERPT = [
    (1, 1, "N", (1, 1, 1), (1, 1, 1, 0)),
    (2, 1, "N", (1, 2, 1), (0, 0, 0, 1)),
    (3, 1, "M", (1, 1, 1), (1, 1, 1, 1)),
    (4, 1, "D", (1, 1, 1), (0, 1, 0, 0)),
    (5, 2, "F", (1, 1, 1), (0, 1, 1, 0)),
    (6, 2, "N", (1, 1, 1), (1, 0, 1, 1)),
    (7, 2, "F", (2, 1, 1), (0, 1, 1, 0)),
    (8, 2, "D", (1, 1, 1), (1, 0, 1, 0)),
    (9, 2, "M", (1, 1, 1), (1, 1, 1, 1)),
    (10, 2, "F", (1, 1, 1), (0, 0, 0, 1)),
    (11, 2, "M", (2, 1, 1), (1, 1, 1, 1)),
    (12, 2, "F", (2, 1, 1), (1, 1, 0, 0)),
]
# (original ID, gender, arrival, discharge, speciality, room preference, required, preferred)
PATIENT_EXCERPT = [
    (1,"M",0,5,1,4,(1,0,0,0),(0,0,1,1)),
    (2,"M",0,6,3,2,(0,0,0,1),(1,1,1,1)),
    (3,"M",0,4,1,2,(1,0,0,0),(0,1,1,0)),
    (4,"F",0,13,4,2,(1,0,0,0),(1,1,1,0)),
    (6,"F",0,4,1,4,(0,0,1,0),(1,1,1,1)),
    (7,"F",0,1,1,4,(0,0,0,0),(0,0,1,1)),
    (8,"M",0,6,2,1,(0,0,0,0),(1,1,1,1)),
    (73,"M",1,6,1,2,(1,0,0,1),(1,1,0,1)),
    (83,"F",1,2,3,2,(1,0,0,0),(1,1,1,1)),
    (86,"F",1,2,1,2,(0,0,1,0),(0,1,1,0)),
    (133,"F",2,11,4,1,(0,1,0,0),(1,1,1,1)),
    (140,"M",2,8,2,1,(1,0,0,1),(0,1,1,1)),
    (143,"F",2,7,2,1,(0,0,0,1),(0,1,1,1)),
    (172,"M",3,7,1,4,(1,1,0,0),(0,1,0,1)),
]


def published_excerpt(seed, acc):
    rng = random.Random(seed)
    rooms = {r: dict(capacity=cap, gender=gender, degrees=dict(zip((1,2,3), degrees)), properties=props)
             for r,cap,gender,degrees,props in ROOM_EXCERPT}
    patients = {}
    costs = {}
    for pid,gender,arrival,depart,speciality,preference,required,preferred in PATIENT_EXCERPT:
        patients[pid] = dict(gender=gender, arrival=arrival, departure=depart,
                             estimated_departure=max(arrival+1,depart+rng.randint(-acc,acc)))
        for rid, room in rooms.items():
            required_cost = 50*sum(a and not b for a,b in zip(required,room["properties"]))
            preferred_cost = 20*sum(p and not a and not b for p,a,b in zip(preferred,required,room["properties"]))
            preference_cost = 8*max(0,room["capacity"]-preference)
            speciality_cost = 10*(room["degrees"].get(speciality,3)-1)
            costs[pid,rid] = required_cost+preferred_cost+preference_cost+speciality_cost
    return patients,rooms,costs


def original_run(seed, acc, allow_moves):
    patients,rooms,costs=published_excerpt(seed,acc)
    previous={}
    history=[]
    for t in range(max(p["departure"] for p in patients.values())):
        active={pid:{"gender":p["gender"],"estimated_departure":p["estimated_departure"]}
                for pid,p in patients.items() if p["arrival"]<=t<p["departure"]}
        previous={p:r for p,r in previous.items() if p in active}
        result,expected_cost=reactive(active,rooms,t,previous,costs,allow_moves)
        moved=sum(previous[p]!=result[p] for p in previous)
        # Realized one-day suitability plus gender conflicts and actual moves;
        # exclude prediction error from measurement. Not the paper's full-instance statistic.
        realized_active={p:{"gender":active[p]["gender"],"estimated_departure":t+1} for p in active}
        realized=reactive_cost(realized_active,rooms,t,previous,costs,result,allow_moves)
        if realized is None:
            raise AssertionError("Realized original-model constraints failed")
        history.append(dict(day=t,active=len(active),moves=moved,expected_cost_tenths=expected_cost,
                            realized_cost_tenths=realized,assignment=result))
        previous=result
    return dict(seed=seed,acc=acc,allow_moves=allow_moves,realized_cost=sum(h["realized_cost_tenths"] for h in history)/10,
                moves=sum(h["moves"] for h in history),decisions=history)


def check_hand_case():
    active={"a":{"gender":"F","estimated_departure":3},"b":{"gender":"M","estimated_departure":2},
            "c":{"gender":"F","estimated_departure":3}}
    rooms={"r1":{"gender":"D","capacity":2},"r2":{"gender":"N","capacity":2}}
    costs={(p,r):10*(r!=("r1" if p in ("a","b") else "r2")) for p in active for r in rooms}
    checks=[]
    for allow in (False,True):
        previous={"a":"r2","b":"r1"}
        assignment,obj=reactive(active,rooms,0,previous,costs,allow)
        enumerated=[reactive_cost(active,rooms,0,previous,costs,dict(zip(active,values)),allow)
                    for values in itertools.product(rooms,repeat=len(active))]
        expected=min(v for v in enumerated if v is not None)
        assert obj==expected
        checks.append(dict(allow_moves=allow,assignment=assignment,solver_objective=obj,brute_force_objective=expected))
    return checks


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    hand=check_hand_case()
    runs=[original_run(seed,acc,allow) for seed in (11,22,33) for acc in (0,2) for allow in (False,True)]
    out={"paper":"https://doi.org/10.1007/s10479-013-1478-1","scope":"reactive model and public instance 8 subset; no original full-instance reproduction or anticipatory model",
         "source":"https://people.cs.kuleuven.be/~tony.wauters/wim.vancroonenburg/pas/testdata8.txt",
         "subset":{"room_ids":[r[0] for r in ROOM_EXCERPT],"patient_ids":[p[0] for p in PATIENT_EXCERPT],"room_capacity":sum(r[1] for r in ROOM_EXCERPT)},
         "cost_description":"Public penalty weights times 10, reported realized daily suitability+gender conflicts+actual transfer cost; original published full-instance numerical results not claimed.",
         "hand_checks":hand,"runs":runs,"status":"passed"}
    args.output.write_text(json.dumps(out,indent=2),encoding="utf-8")
    print(f"Vancroonenburg: {len(runs)} public-subset runs and {len(hand)} brute-force checks passed")


if __name__=="__main__":
    main()
