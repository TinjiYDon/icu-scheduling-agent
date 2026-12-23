"""Wan et al. (2023), DOI 10.1038/s41598-023-45777-x.

The snapshot adapter and the separate synthetic two-stage experiment reuse
only the NSGA-II engine. Neither calls an exact solver for warm starts.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path
from time import perf_counter

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "case_study"))
import research_model as model


def _dominates(a, b):
    return a != b and all(x <= y for x, y in zip(a, b))


def _survivors(pool, size):
    """Non-dominated sorting on distinct objective tuples, crowding on individuals."""
    groups = defaultdict(list)
    for genome, key in pool:
        groups[key].append(genome)
    keys = sorted(groups)
    losses = dict.fromkeys(keys, 0)
    wins = defaultdict(list)
    # With lexicographically ordered keys, a later key cannot dominate an earlier one.
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if _dominates(a, b):
                losses[b] += 1
                wins[a].append(b)
    layer = [a for a in keys if losses[a] == 0]
    members = []
    rank = 0
    while len(members) < size:
        level = [(g, a) for a in layer for g in groups[a]]
        dist = [0.] * len(level)
        for j in range(len(keys[0])):
            order = sorted(range(len(level)), key=lambda i: level[i][1][j])
            lo, hi = (level[i][1][j] for i in (order[0], order[-1]))
            if hi == lo:
                continue
            dist[order[0]] = dist[order[-1]] = math.inf
            for left, mid, right in zip(order, order[1:], order[2:]):
                dist[mid] += (level[right][1][j] - level[left][1][j]) / (hi - lo)
        members.extend((level[i], (rank, -dist[i])) for i in
                       sorted(range(len(level)), key=lambda i: -dist[i])[:size-len(members)])
        next_layer = []
        for a in layer:
            for b in wins[a]:
                losses[b] -= 1
                if losses[b] == 0:
                    next_layer.append(b)
        layer = next_layer
        rank += 1
    return members


def _search(initial, child, evaluate, rng, population, generations, deadline=math.inf,
            reserve_per_point=0.):
    """Minimize all key components. Archive also includes partial last batches."""
    if population < 2 or generations < 0:
        raise ValueError("Expected population >= 2, generations >= 0")
    archive, seen = {}, set()
    pool = []
    evaluations = completed = 0
    sorting_cost = 0.

    def expired(extra=0.):
        return perf_counter() + reserve_per_point * (1 + len(archive)) + extra >= deadline

    def observe(g):
        nonlocal evaluations
        key = evaluate(g)
        pool.append((g, key))
        evaluations += 1
        if key in seen:
            return
        seen.add(key)
        if any(_dominates(other, key) for other in archive):
            return
        for old in list(archive):
            if _dominates(key, old):
                del archive[old]
        archive[key] = g

    def tournament():
        a, b = rng.choice(members), rng.choice(members)
        return (a if a[1] <= b[1] else b)[0][0]

    for i in range(population):
        if i and expired():
            break
        observe(initial(i))
    for _ in range(generations):
        if expired(max(sorting_cost, 0.00000015 * len(pool)**2)):
            break
        before = perf_counter()
        rng.shuffle(pool)
        members = _survivors(pool, population)
        sorting_cost = (perf_counter() - before) * 1.4
        pool = [item for item, rank in members]
        for _ in range(population):
            if expired():
                break
            observe(child(tournament(), tournament()))
        if len(pool) < 2 * population:
            break
        completed += 1
    return archive, dict(evaluations=evaluations, unique_vectors=len(seen),
                         generations=completed, budget_limited=completed < generations)


def wan_front(rows, zones, previous, max_moves, *, seed=0, time_limit=None,
              population=100, generations=200, variant="wan"):
    """Snapshot NSGA-II on zone genes with -1 for waiting. Soft wall-time budget."""
    started = perf_counter()
    if variant not in ("standard", "wan") or (time_limit is not None and time_limit < 0):
        raise ValueError("Invalid variant or time limit")
    deadline = math.inf if time_limit is None else started + time_limit
    previous = previous or {}
    model._check_input(rows, zones, previous, max_moves)
    rows = sorted(rows, key=lambda r: (r.get("rank", 0), r["pid"]))
    ids = [r["pid"] for r in rows]
    weights = [r["W"] for r in rows]
    los = [r.get("estimated_los_steps", 1) for r in rows]
    labels = sorted(set(zones.values()))
    code = {z: i for i, z in enumerate(labels)}
    counts = Counter(zones.values())
    caps = [counts[z] for z in labels]
    pref = [code.get(r["zone"], -2) for r in rows]
    home = {i: code[zones[previous[p]]] for i, p in enumerate(ids) if p in previous}
    n = len(ids)
    new = [i for i in range(n) if i not in home]
    target = min(n, len(zones))
    rng = random.Random(seed)
    repairs = reinsertions = 0

    def free_zone(free):
        return rng.choice([z for z, count in enumerate(free) if count])

    def repair(genes, guided=False):
        nonlocal repairs, reinsertions
        free = caps.copy()
        fixed = [-1] * n
        changed = [i for i in home if genes[i] >= 0 and genes[i] != home[i]]
        movable = set(rng.sample(changed, min(len(changed), max_moves)))
        for i, z in home.items():
            if i not in movable:
                fixed[i] = z
                free[z] -= 1
        # Assign moved incumbents before any newcomer, even if their proposal conflicts.
        for i in sorted(movable):
            z = genes[i] if free[genes[i]] else free_zone(free)
            fixed[i] = z
            free[z] -= 1
        active = [i for i in new if genes[i] >= 0]
        rng.shuffle(active)
        for i in active:
            z = genes[i]
            if free[z]:
                fixed[i] = z
                free[z] -= 1
        missing = target - len(zones) + sum(free)
        if missing:
            choices = [i for i in new if fixed[i] < 0]
            rng.shuffle(choices)
            if guided:
                choices.sort(key=lambda i: (-weights[i], los[i]))
            for i in choices[:missing]:
                z = pref[i]
                if not guided or z < 0 or not free[z]:
                    z = free_zone(free)
                free[z] -= 1
                fixed[i] = z
            reinsertions += missing
        repairs += fixed != genes
        return tuple(fixed)

    def initial(i):
        if i:
            available = [z for z, c in enumerate(caps) for _ in range(c)]
            rng.shuffle(available)
            g = available[:target] + [-1] * (n-target)
            rng.shuffle(g)
            return repair(g)
        # Both methods receive exactly this simple greedy starting solution.
        free = caps.copy()
        g = [-1] * n
        for j, z in home.items():
            free[z] -= 1
            g[j] = z
        for j in sorted(new, key=lambda j: -weights[j])[:target-len(home)]:
            z = pref[j]
            if z < 0 or not free[z]:
                z = free.index(max(free))
            g[j] = z
            free[z] -= 1
        return tuple(g)

    def child(a, b):
        guided = variant == "wan"
        g = list(a)
        if rng.random() < .7:
            if guided and n >= 2:
                # Exchange two placements, preferring the second parent's suggestion.
                i = rng.randrange(n)
                options = [j for j in range(n) if j != i and a[j] == b[i] != a[i]]
                j = rng.choice(options) if options else rng.randrange(n)
                g[i], g[j] = g[j], g[i]
            else:
                g = [x if rng.random() < .5 else y for x, y in zip(a, b)]
        if n and labels and rng.random() < .1:
            i = rng.randrange(n)
            if guided and i not in home and g[i] >= 0:
                waiting = [j for j in new if g[j] < 0 and los[j] <= los[i]]
                if waiting:
                    j = rng.choice(waiting)
                    g[i], g[j] = -1, g[i]
                else:
                    g[i] = -1
            else:
                g[i] = rng.randrange(-1, len(labels))
        if guided and labels:
            # A vacancy can be created by removing a mismatched newcomer,
            # or by attempting to move an incumbent into its preferred zone.
            bad = [i for i, z in enumerate(g) if z >= 0 and z != pref[i] and pref[i] >= 0]
            if bad and rng.random() < .5:
                i = rng.choice(bad)
                g[i] = pref[i]
        return repair(g, guided)

    def key(g):
        return (-sum(w for z, w in zip(g, weights) if z >= 0),
                sum(z >= 0 and z != p for z, p in zip(g, pref)),
                sum(g[i] != z for i, z in home.items()))

    archive, stats = _search(initial, child, key, rng, population, generations, deadline,
                             0.00004 + .000002 * (n + len(zones)))
    front = []
    for objective in sorted(archive):
        selected = {p: labels[z] for p, z in zip(ids, archive[objective]) if z >= 0}
        assignment = model._assign_beds(selected, zones, previous)
        f = model.evaluate(rows, zones, assignment, previous)
        sol = dict(assignment=assignment, waiting=sorted(set(ids)-set(assignment)), f=f)
        model.validate(rows, zones, sol, previous, max_moves)
        if objective != (-f[1], f[4], f[5]):
            raise RuntimeError("Genome and physical bed objectives differ")
        front.append(sol)
    end = perf_counter()
    return dict(front=front, selected=front[0], variant=variant, complete=False, **stats,
                repairs=repairs, repair_fraction=repairs/stats["evaluations"],
                reinsertions=reinsertions, runtime_seconds=end-started, over_budget=end > deadline)


# Paper experiment. A patient record is (earliest day, LOS or residual LOS,
# loss in tenths, extra days). Day numbers start at one. The schedule is a
# sparse X_it matrix, i.e. an ID maps to exactly one day when accepted.
def _synthetic(seed, n):
    gen = np.random.default_rng(seed)
    emergency = {}
    for day, count in enumerate(gen.poisson(5., 7), 1):
        for _ in range(count):
            emergency[20001 + len(emergency)] = (day, int(gen.integers(1, 5)), 0, 0)
    # Table 2 rows with a complete elective record.
    known = {1:(1,3,1), 2:(1,2,1), 3:(1,1,5), 16:(1,3,9),
             73:(7,1,9), 74:(7,3,5), 75:(7,2,5), 80:(7,1,1)}
    def extension():
        return int(gen.choice(5, p=[.40, .25, .20, .10, .05]))
    current = {10001+i: (1, rem, 0, extension()) for i, rem in enumerate([1, 2, 1])}
    elective = {}
    for p in range(1, n+1):
        attrs = known.get(p) or (int(gen.integers(1, 8)), int(gen.integers(1, 4)),
                                 int(gen.choice([1, 5, 9])))
        elective[p] = (*attrs, extension())
    return dict(Q=24, T=7, Mp=[12]*7, current=current, emergency=emergency, elective=elective)


def _days(day, duration, horizon):
    return range(day-1, min(horizon, day-1+duration))


def _measure(case, plan, first=None):
    """Independent set-based reconstruction, separate from evolutionary scoring."""
    q, t = case["Q"], case["T"]
    people = case["current"] | case["emergency"] | case["elective"]
    if not case["current"].keys() <= plan.keys() <= people.keys():
        raise ValueError("Missing incumbent or unknown patient")
    rosters = [set() for _ in range(t)]
    emergency = [0] * t
    delays = []
    for p, day in plan.items():
        expected, los, cost, extra = people[p]
        if not expected <= day <= t or (p not in case["elective"] and expected != day):
            raise ValueError("Invalid day")
        if p in case["elective"]:
            delays.append(cost * (day - expected))
        if p in case["emergency"]:
            emergency[day-1] += 1
        for d in range(1, t+1):
            if day <= d < day + los + (extra if first is not None else 0):
                rosters[d-1].add(p)
    total = list(map(len, rosters))
    offers = len(case["emergency"])
    ratio = sum(e/m for e, m in zip(emergency, case["Mp"]))
    if any(e > m for e, m in zip(emergency, case["Mp"])):
        raise ValueError("Emergency intake above finite scenario bound")
    result = dict(plan=plan, rosters=[sorted(s) for s in rosters], daily=total,
                  emergency_admitted=emergency, emergency_offers=offers,
                  accepted_fraction=sum(emergency)/offers if offers else None,
                  elective_admitted=len(delays), f11=sum(total)/(q*t),
                  f12=sum(delays)/(10*len(delays)) if delays else None,
                  f13=ratio, f13_daily_mean=ratio/t, peak_above_Q=max(0, max(total)-q),
                  carry_and_electives_within_Q=all(x-e <= q for x,e in zip(total, emergency)))
    if first is not None:
        guard = (result["f11"] >= first["f11"] and result["f12"] is not None
                 and result["f12"] <= first["f12"] and ratio >= first["f13"])
        result.update(f21=sum(len(s.intersection(old)) for s, old in zip(rosters, first["rosters"])),
                      f22=max(x-y for x,y in zip(total, first["daily"])), guards_15_17=guard)
    return result


def _priority_plan(case, first=None, elective_first=False):
    """Initial current/emergency block or either fixed-Q second-stage fallback."""
    load = [0]*case["T"]
    intake = [0]*case["T"]
    plan = {}
    def insert(p, record, day):
        _, los, _, extra = record
        days = _days(day, los + (extra if first is not None else 0), case["T"])
        if any(load[d] >= case["Q"] for d in days):
            return
        if p in case["emergency"]:
            if intake[day-1] >= case["Mp"][day-1]:
                return
            intake[day-1] += 1
        for d in days:
            load[d] += 1
        plan[p] = day
    for p, record in case["current"].items():
        insert(p, record, 1)
    groups = ["elective", "emergency"] if elective_first else ["emergency", "elective"]
    for group in groups:
        if group == "elective" and first is None:
            continue
        for p, record in case[group].items():
            day = record[0] if group == "emergency" else first["plan"].get(p)
            if day is not None:
                insert(p, record, day)
    return plan


def _evolve_stage(case, rng, population, generations, first=None):
    """Original-admission-day search under one fixed emergency realization.

    Recall keeps all accepted emergencies. Eq.20 limits carry-in + today's
    electives, allowing same-day emergency arrivals to exceed Q. Every
    retained roster is independently checked against (15)-(17).
    """
    q, t = case["Q"], case["T"]
    base = _priority_plan(case)
    fixed = _measure(case, base, first)
    caps = [q + (e if first else 0) for e in fixed["emergency_admitted"]]
    if any(x > cap for x, cap in zip(fixed["daily"], caps)):
        raise ValueError("Emergency block alone violates (20)")
    elective = case["elective"]
    due = {p: record[0] for p, record in elective.items()}
    duration = {p: los + (extra if first else 0) for p, (_, los, _, extra) in elective.items()}
    reinsert = sorted(elective, key=lambda p: (duration[p], -elective[p][2]))
    inherited = {p: d for p, d in first["plan"].items() if p in elective} if first else {}
    windows = {(p, d): _days(d, duration[p], t) for p in elective for d in range(due[p], t+1)}
    counters = Counter()

    def pack(proposals, order):
        load = fixed["daily"].copy()
        accepted = {}
        def put(p, day):
            span = windows[p, day]
            if any(load[k] >= caps[k] for k in span):
                return False
            for k in span:
                load[k] += 1
            accepted[p] = day
            return True
        for p, d in proposals:
            if d >= due[p]:
                put(p, d)
        for p in order:
            if p not in accepted:
                for d in range(due[p], t+1):
                    if put(p, d):
                        counters["insertions"] += 1
                        break
        return accepted, load

    def initial(i):
        order = list(elective)
        rng.shuffle(order)
        proposals = list(inherited.items())
        rng.shuffle(proposals)
        if i % 3 == 1:
            proposals = []
            order.sort(key=due.get)
            proposals = [(p, due[p]) for p in order]
        return pack(proposals, order)

    def child(a, b):
        plan = a[0].copy()
        if len(plan) >= 2 and rng.random() < .7:
            x, y = rng.sample(list(plan), 2)
            if plan[x] >= due[y] and plan[y] >= due[x] and plan[x] != plan[y]:
                plan[x], plan[y] = plan[y], plan[x]
                counters["date_swap_proposals"] += 1
        if plan and rng.random() < .1:
            x = rng.choice(list(plan))
            day = plan[x]
            possible = [p for p in elective if p not in plan and due[p] <= day
                        and duration[p] <= duration[x]]
            if possible:
                plan[rng.choice(possible)] = plan.pop(x)
                counters["replacements"] += 1
        # Try shorter stays and greater loss first. Restore conflicts after a swap.
        return pack(plan.items(), reinsert)

    def key(g):
        plan, load = g
        delay = sum((d-due[p])*elective[p][2] for p,d in plan.items()) / (10*len(plan)) if plan else math.inf
        occ = sum(load)/(q*t)
        if first is None:
            return -occ, delay, -fixed["f13"]
        violation = (max(0, first["f11"] - occ) + max(0, delay - first["f12"])
                     + max(0, first["f13"] - fixed["f13"]))
        if violation:
            # Feasibility first: every feasible key strictly dominates this sentinel.
            return violation, t+q+violation
        same = fixed["f21"] + sum(p in first["rosters"][k] for p,d in plan.items()
                                   for k in windows[p,d])
        return -same, max(x-y for x,y in zip(load, first["daily"]))

    front, stats = _search(initial, child, key, rng, population, generations)
    verified = []
    for k in sorted(front):
        if first and k[0] > 0:
            continue
        plan, load = front[k]
        item = _measure(case, base | plan, first)
        if item["daily"] != load or not item["carry_and_electives_within_Q"]:
            raise RuntimeError("Day-by-day reconstruction failed")
        if first is None:
            expected = (-item["f11"], item["f12"], -item["f13"])
            if item["peak_above_Q"]:
                raise RuntimeError("Stage one capacity exceeded")
        else:
            expected = (-item["f21"], item["f22"])
            if not item["guards_15_17"]:
                raise RuntimeError("Recall violated stage one guard")
        if k != expected:
            raise RuntimeError("Objective mismatch")
        verified.append(item)
    return dict(**stats, **counters, front=verified, verified=len(verified))


def _microcase():
    case = dict(Q=2, T=3, Mp=[2]*3, current={10001:(1,1,0,1)},
                emergency={20001:(1,1,0,0), 20002:(1,1,0,0), 20003:(2,1,0,0), 20004:(3,1,0,0)},
                elective={1:(1,1,5,1), 2:(3,1,9,0)})
    plan = _priority_plan(case) | {1:2, 2:3}
    s1 = _measure(case, plan)
    s2 = _measure(case, plan, s1)
    if not (s1["daily"] == [2,2,2] and s1["f11"] == 1 and s1["f12"] == .25
            and s1["f13"] == 1.5 and s1["accepted_fraction"] == .75
            and s2["daily"] == [2,3,3] and s2["f21"] == 6 and s2["f22"] == 1
            and s2["guards_15_17"] and s2["carry_and_electives_within_Q"]):
        raise RuntimeError("Two-bed hand calculation failed")
    rng = random.Random(0)
    search1 = _evolve_stage(case, rng, 16, 12)
    search2 = _evolve_stage(case, rng, 16, 12, s1)
    if s1 not in search1["front"] or s2 not in search2["front"]:
        raise RuntimeError("Expected hand-calculated point absent")
    return dict(case=case, stage1=s1, stage2=s2, hand_check=True,
                recovered_by_nsga2=True, population=16, generations=12, seed=0)


def _run_case(seed, n):
    case = _synthetic(seed, n)
    rng = random.Random(seed)
    stage1 = _evolve_stage(case, rng, 100, 200)
    first = stage1["front"][0]
    unchanged_plan = _measure(case, first["plan"], first)
    if unchanged_plan["peak_above_Q"]:
        recall = _evolve_stage(case, rng, 100, 200, first)
    else:
        recall = dict(front=[unchanged_plan], verified=1, skipped="Within Q")
    # Check the no-extension control and the finite-bound sensitivity without
    # changing the actual admissions or using a different random realization.
    zero = case.copy()
    for group in ("elective", "current"):
        zero[group] = {p: (*a[:3], 0) for p, a in case[group].items()}
    control = _measure(zero, first["plan"], first)
    if control["f21"] != sum(first["daily"]) or control["f22"] or not control["guards_15_17"]:
        raise RuntimeError("No-extension control failed")
    alt = _measure(case | {"Mp":[15]*7}, first["plan"])
    return dict(case=case, n_elective=n, stage1=stage1, selected_index=0,
                extension_without_rescheduling=unchanged_plan,
                elective_first=_measure(case, _priority_plan(case, first, True), first),
                emergency_first=_measure(case, _priority_plan(case, first, False), first),
                recall=recall, no_extension_control=dict(f21=control["f21"], f22=control["f22"]),
                fixed_plan_Mp15_f13=alt["f13"])


def original(seed=20261221):
    return dict(
        sources=["https://www.nature.com/articles/s41598-023-45777-x",
                 "https://pmc.ncbi.nlm.nih.gov/articles/PMC10622532/"],
        scope="Mechanism reconstruction on synthetic scenarios. No replication of Lyon hospital outcomes.",
        seed=seed, numpy=np.__version__, python=sys.version.split()[0],
        parameters=dict(population=100, generations=200, crossover=.7, mutation=.1,
                        emergency_lambda=5., extension_days=[0,1,2,3,4], probabilities=[.4,.25,.2,.1,.05]),
        assumptions=[
            "Patient arrays give expected day, LOS or current residual LOS, loss in tenths, additional days.",
            "Text and Table 2 use 80 electives. Table 3 uses 100. Run both with a shared first 80.",
            "Table 2 supplies residual LOS and elective IDs 1,2,3,16,73,74,75,80. Other elective days 1-7, LOS 1-3 and loss levels are independent discrete uniform draws.",
            "One PCG64 emergency realization per case. Poisson(5) daily arrivals and discrete uniform LOS 1-4 are assumptions. Individuals share the same accepted emergencies, so f13 is constant within this search.",
            "Mp=12 per day extends the paper's example. Poisson has unbounded support. Excess applications remain unserved. f13 is the sum in (3), distinct from its daily mean and the actual acceptance fraction.",
            "Admission counts once. Carry-in excludes same-day arrivals. Stage 1 limits total planned occupancy to Q. Unscheduled electives incur no delay, undefined mean if none.",
            "Table 5 is interpreted as extra days, equivalent to R=extra/base in (24)-(27). This is a synthetic interpretation of extension units.",
            "Patient ID sets by day define (13). (14) compares daily totals against stage 1. Physical peak above Q is reported separately.",
            "Stage 1 selection maximizes occupancy then minimizes delay. Both priority comparators retain the original elective dates if they fit, cap at Q and need not meet (15)-(17).",
            "Recall enforces (15)-(17) and limits carry-in plus new electives to Q in (20). Today's emergencies can require extra beds. f11 remains normalized by base Q even above capacity.",
            "Search uses tournament selection, within-plan date swaps, no-longer-stay replacements and short-LOS/high-loss reinsertion. A fixed scenario is optimized once per size, without a proof of Pareto completeness.",
            "No-extension and Mp=15 sensitivities hold the first-stage plan fixed. All retained search points are rechecked via daily ID sets."
        ], microcase=_microcase(), results=[_run_case(seed, n) for n in (80, 100)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261221)
    args = parser.parse_args()
    result = original(args.seed)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2),
                           encoding="utf-8")
    for item in result["results"]:
        first = item["stage1"]["front"][0]
        print(item["n_elective"], first["daily"], first["f12"], first["f13"],
              [(s["f21"], s["f22"]) for s in item["recall"]["front"]])
