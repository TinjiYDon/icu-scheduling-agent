"""ICU adaptation of Bertsimas & Pauphilet, §§3–4 and EC.2.4.

One common individual action and a robust adjustable integer admission flow
per future period and ward. Only the individual action is executed. See
output/icu_paper_run/hifo/README.md for the precise costs and scope.
"""
from collections import Counter, defaultdict
from math import gcd
from time import perf_counter

from ortools.sat.python import cp_model

from evaluation import check_assignment, score_at
from exact import _assign_beds, _check_input
from stability_model import priority_cutoff


def _affine(model, demand, cap, adaptive):
    """Integer values on the given support, with an unrestricted rational slope.

    For integer g_i, differences from the smallest input have gcd d. By
    Bezout's identity all integer-valued affine functions on this support
    have slope k/d for integer k. Endpoint bounds suffice by monotonicity.
    """
    lo, hi = min(demand), max(demand)
    a = model.new_int_var(0, cap, "")
    model.add_hint(a, 0)
    if not adaptive or lo == hi:
        return [a]*len(demand), None
    d = gcd(*(v-lo for v in demand))
    span = (hi-lo)//d
    b = model.new_int_var(-(cap//span), cap//span, "")
    model.add_hint(b, 0)
    model.add_linear_constraint(a + span*b, 0, cap)
    return [a + ((v-lo)//d)*b for v in demand], (b,d)


def decide(rows, zones, prev, M, paths, tick, move_cost=1, time_limit=2.0, *,
           adaptive=True, reserve=None, audit=False):
    """Minimize immediate cost + worst total future cost on a finite support."""
    start = perf_counter()
    _check_input(rows, zones, prev, M)
    price = round(10*move_cost)
    if price != 10*move_cost or price < 0 or time_limit < 0:
        raise ValueError("Expected nonnegative tenth-unit prices and time limit")
    caps = Counter(zones.values())
    wards = sorted(caps)
    H = paths[0]["horizon"]-tick-1 if paths else 0
    ids = {r["pid"] for r in rows}
    admitted = paths[0]["admitted"] if paths else {}
    arrivals = []
    for path in paths:
        if (path["initial"] != prev or path["root_tick"] != tick or H < 0
                or path["horizon"] != tick+1+H
                or any(path["admitted"][p] != admitted[p] for p in prev)
                or {p for p,x in path["patients"].items() if x["arrival"]<=tick} != ids):
            raise ValueError("Forecast root does not agree with current state")
        arrivals.append(Counter((x["arrival"]-tick,x["zone"])
                                for x in path["patients"].values()
                                if tick < x["arrival"] <= tick+H))
    k, required, eligible, best = priority_cutoff(rows, zones, prev)
    if k == len(eligible):
        required = eligible
    # Patients in one group have identical costs, old wards, priority eligibility
    # and potential discharge indicators. Group counts lift exactly to individuals.
    groups = defaultdict(list)
    pending = Counter()
    released = 0
    for row in sorted(rows, key=lambda r:r["pid"]):
        p, pref = row["pid"], row["zone"]
        old = zones[prev[p]] if p in prev else None
        if old is None:
            pending[pref] += 1
            if p not in eligible:
                continue
        elapsed = tick-admitted[p] if paths and p in prev else 0
        signature = []
        for path in paths:
            person = path["patients"][p]
            duration = int(person["service_steps"])-elapsed
            if (duration <= 0 or elapsed < 0 or person["zone"] != pref
                    or score_at(person,tick) != row["score"]):
                raise ValueError("Inconsistent conditional discharge forecast")
            signature.append(min(duration,H+1))
            released += int(p in prev and duration <= H)
        groups[old,pref,p in required,tuple(signature)].append(p)
    if reserve is None:
        net = sum(sum(x.values()) for x in arrivals)-released
        reserve = max(0, round(net/len(paths))) if paths and H else 0
    if reserve < 0 or int(reserve) != reserve:
        raise ValueError("Expected a nonnegative integral terminal reserve target")
    reserve = int(reserve)
    # Immediate maximal census and strict priority, with a complete zero-flow hint.
    fallback = {p:zones[b] for p,b in prev.items()}
    free = caps.copy()
    free.subtract(fallback.values())
    order = sorted((r for r in rows if r["pid"] in eligible),key=lambda r:(-r["W"],r["pid"]))[:k]
    for row in sorted(order,key=lambda r:free[r["zone"]]==0):
        g = row["zone"]
        if free[g]==0:
            g = next(g for g in wards if free[g])
        fallback[row["pid"]] = g
        free[g] -= 1
    model = cp_model.CpModel()
    root, mismatch, moves = {}, [], []
    starts = defaultdict(list)
    for key, group in groups.items():
        old,pref,forced,_ = key
        hint = Counter(fallback[p] for p in group if p in fallback)
        x = {}
        for g in wards:
            ub = min(len(group),caps[g],M if old is not None and old != g else len(group))
            if not ub:
                x[g] = 0
                continue
            v = x[g] = model.new_int_var(0,ub,"")
            model.add_hint(v,hint[g])
            if g != pref:
                mismatch.append(v)
        root[key] = x
        if old is not None or forced:
            model.add(sum(x.values()) == len(group))
        else:
            model.add(sum(x.values()) <= len(group))
        if old is not None:
            moves.append(len(group)-x[old])
        else:
            starts[pref].extend(x.values())
    model.add(sum(moves) <= M)
    model.add(sum(sum(x) for x in starts.values()) == k)
    full = len(rows) >= len(zones)
    load = {g:sum(x[g] for x in root.values()) for g in wards}
    for g in wards:
        model.add(load[g] == caps[g] if full else load[g] <= caps[g])
    queue = sum(pending.values())-k
    hint_starts = Counter(r["zone"] for r in order)
    wait10 = sum(r["W"] for r in rows)//100 - best//100
    current = wait10 + 10*sum(mismatch) + price*sum(moves)
    future = 0
    slopes, flows = {}, {}
    if H:
        for h in range(1,H+1):
            for g in wards:
                d = [a[h,g] for a in arrivals]
                flows[h,g], phi = _affine(model,d,caps[g],adaptive)
                if phi is not None:
                    slopes[h,g] = phi
        upper = max(queue+sum(a.values()) for a in arrivals)
        future = model.new_int_var(0,2*H*upper+reserve,"worst_cost")
        worst_hint = 0
        for s,a in enumerate(arrivals):
            cumulative = Counter()
            served = dict.fromkeys(wards,0)
            cost = hint_cost = 0
            for h in range(1,H+1):
                for (t,g),n in a.items():
                    if t == h:
                        cumulative[g] += n
                available = queue + sum(cumulative.values())
                total_released = []
                for g in wards:
                    # Never use += here. OR-Tools SumArray mutates in-place,
                    # changing prior costs and the saved period-specific flows.
                    served[g] = cp_model.LinearExpr.sum([flows[i,g][s] for i in range(1,h+1)])
                    discharged = sum(x[g] for key,x in root.items() if key[3][s] <= h)
                    total_released.append(discharged)
                    model.add(served[g] <= (0 if full else caps[g]-load[g]) + discharged)
                n_served = sum(served.values())
                model.add(n_served <= available)
                cost += available - n_served
                hint_cost += 2*available
                for g in sorted(pending.keys() | cumulative.keys()):
                    n = pending[g]+cumulative[g]
                    if not n:
                        continue
                    unmet = model.new_int_var(0,n,"")
                    model.add(unmet >= n - sum(starts[g]) - served.get(g,0))
                    model.add_hint(unmet,n-hint_starts[g])
                    cost += unmet
            if reserve:
                shortage = model.new_int_var(0,reserve,"")
                remaining = len(zones)-min(len(rows),len(zones))+sum(total_released)-n_served
                model.add(shortage >= reserve - remaining)
                model.add_hint(shortage,reserve)
                cost += shortage
            model.add(future >= cost)
            worst_hint = max(worst_hint,hint_cost+reserve)
        model.add_hint(future,worst_hint)
    model.minimize(current + 10*future)
    solver = cp_model.CpSolver()
    params = solver.parameters
    params.num_search_workers = 1
    params.random_seed = 0
    params.max_time_in_seconds = time_limit
    params.linearization_level = 2
    params.cp_model_probing_level = 0
    params.symmetry_level = 0
    params.max_presolve_iterations = 1
    code = solver.solve(model)
    solved = code in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    selected = {}
    if solved:
        for key,x in root.items():
            pos = 0
            for g,v in x.items():
                count = int(solver.value(v))
                selected.update(dict.fromkeys(groups[key][pos:pos+count],g))
                pos += count
    elif code == cp_model.UNKNOWN:
        selected = fallback
    else:
        raise ValueError(f"Unexpected flow status {solver.status_name(code)} {model.validate()}")
    assignment = _assign_beds(selected,zones,prev)
    f = check_assignment(rows,zones,prev,M,assignment)
    if best != f[1] or (solved and f[5] != solver.value(sum(moves))):
        raise AssertionError("Inconsistent first stage after assigning physical beds")
    stats = dict(mode="restricted_affine" if adaptive else "known_recourse",
                 paths=len(paths),horizon=H,move_cost=move_cost,reserve=reserve,
                 status=solver.status_name(code),optimal=code==cp_model.OPTIMAL,
                 feasible=solved,fallback=not solved,fallback_count=int(not solved),
                 objective=solver.objective_value/10 if solved else None,
                 bound=solver.best_objective_bound/10 if solved else None,
                 active_slopes=sum(int(solver.value(b)!=0) for b,d in slopes.values()) if solved else None,
                 slope_count=len(slopes),solver_seconds=solver.wall_time,seconds=perf_counter()-start)
    if audit and solved:
        stats.update(flows={f"{h}/{g}":[int(solver.value(v)) for v in x] for (h,g),x in flows.items()},
                     slopes={f"{h}/{g}":[int(solver.value(b)),d] for (h,g),(b,d) in slopes.items()},
                     current=int(solver.value(current))/10,future=int(solver.value(future)))
    return assignment,stats
