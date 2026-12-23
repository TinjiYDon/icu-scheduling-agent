"""Perfect-information diagnostic. Only the online module is allowed to make decisions."""
from collections import Counter, defaultdict
from dataclasses import dataclass

from ortools.sat.python import cp_model

from evaluation import score_at
from exact import _assign_beds


@dataclass(frozen=True)
class Window:
    move: int = 2
    rematch: int = 0
    admission: int = 0
    first_gain: bool = False


ARMS = {
    "fixed": Window(0),
    "timing": Window(),
    "return": Window(rematch=2),
    "joint": Window(rematch=2, admission=2),
    "first_only": Window(rematch=2, first_gain=True),
    "joint_first": Window(rematch=2, admission=2, first_gain=True),
}


def census(s, trace):
    zones = s["zones"]
    start = {p: 0 for p in s["initial"]}
    moves = defaultdict(list)
    first = {}
    matched = {}
    old = s["initial"]
    for row in trace:
        t = row["t"]
        for p,b in row["assignment"].items():
            start.setdefault(p,t)
            yes = zones[b] == s["patients"][p]["zone"]
            first.setdefault(p,yes)
            if yes:
                matched.setdefault(p,t)
            if p in old and b != old[p]:
                moves[p].append(t)
        old = row["assignment"]
    for p in start:
        matched.setdefault(p,s["horizon"])
    return start, moves, first, matched


def ordinary(patient):
    return max(patient["scores"]) < 4


def eligible_pairs(s, start, window):
    """Swap two overlapping, same-priority requests without altering release counts."""
    if not window:
        return
    patients = s["patients"]
    indexed = defaultdict(list)
    for p,t in start.items():
        if p not in s["initial"] and ordinary(patients[p]):
            indexed[t].append(p)
    for t in sorted(indexed):
        for u in range(t+1, min(s["horizon"],t+window+1)):
            for p in sorted(indexed[t]):
                for q in sorted(indexed.get(u,())):
                    a,b = patients[p],patients[q]
                    if a["zone"] == b["zone"] or b["arrival"] > t:
                        continue
                    if any(score_at(a,h) != score_at(b,h) for h in range(t,u+1)):
                        continue
                    if a["service_steps"] != b["service_steps"] and min(a["service_steps"],b["service_steps"])+t < s["horizon"]:
                        continue
                    yield p,q


def solve(s, trace, cfg, seconds=20, *, fair=False, lock_times=()):
    """Piecewise constant wards, joint admissions and movable change times."""
    horizon = s["horizon"]
    z = s["zones"]
    caps = Counter(z.values())
    wards = sorted(caps)
    start,moves,first,matched = census(s,trace)
    model = cp_model.CpModel()
    pairs = {pair:model.new_bool_var("") for pair in eligible_pairs(s,start,cfg.admission)}
    by_start = defaultdict(lambda:defaultdict(list))
    for (i,j),v in pairs.items():
        by_start[i][start[j]].append(v)
        by_start[j][start[i]].append(v)
        model.add_hint(v,0)

    loads = defaultdict(list)
    wrong = defaultdict(list)
    movement = defaultdict(list)
    strata = defaultdict(list)
    pieces = []
    active_terms = defaultdict(list)
    survivor_load = defaultdict(list)
    survivor_misses = defaultdict(list)
    total_added = []
    later_moves = []
    for p in sorted(start):
        patient = s["patients"][p]
        pref = patient["zone"]
        flexible = ordinary(patient) and bool(cfg.rematch) and not first[p]
        swap = by_start[p]
        if swap:
            own = model.new_bool_var("")
            model.add_exactly_one([own]+[v for vs in swap.values() for v in vs])
            model.add_hint(own,1)
            choices = {start[p]:own, **{a:sum(vs) for a,vs in swap.items()}}
        else:
            choices = {start[p]:1}
        for a,taken in sorted(choices.items()):
            end = min(horizon,a+patient["service_steps"])
            # When a person is shifted, their service clock starts on actual admission.
            breaks = {a,end}
            for u in moves[p]:
                breaks.update(range(max(a+1,u-cfg.move),min(end,u+cfg.move+1)))
            if p in s["initial"] and 0 in moves[p]:
                breaks.add(0)
            cut = sorted(breaks)
            old = {z[s["initial"][p]]:1} if p in s["initial"] else None
            local_moves = []
            local_wrong = []
            additional = []
            first_improvement = None
            for l,r in zip(cut,cut[1:]):
                # A return window can be truncated by genuine discharge only.
                if not flexible:
                    force = r-1 >= matched[p]
                    ban = l < matched[p]
                else:
                    force = (matched[p]<horizon and (r-1 >= matched[p]+cfg.rematch or
                             (r==horizon and matched[p]<horizon)))
                    ban = (l < matched[p]-cfg.rematch or matched[p]==horizon)
                    if l==a and p not in s["initial"] and cfg.first_gain:
                        ban = False
                restrict_gain = ban and first_improvement is not None
                if restrict_gain:
                    ban = False
                if l==a and p not in s["initial"]:
                    if first[p]:
                        force,ban = True,False
                    elif not (cfg.first_gain and flexible):
                        ban = True
                if old is not None and l==0 and p in s["initial"] and not any(u<=cfg.move for u in moves[p]):
                    allowed = [z[s["initial"][p]]]
                else:
                    allowed = [g for g in wards if (not force or g==pref) and (not ban or g!=pref)]
                if len(allowed)==1:
                    x={allowed[0]:taken}
                else:
                    x={g:model.new_bool_var("") for g in allowed}
                    model.add(sum(x.values())==taken)
                    for g,v in x.items():
                        model.add_hint(v,int(a==start[p] and g==z[trace[l]["assignment"][p]]))
                if restrict_gain:
                    model.add(x.get(pref,0)<=first_improvement)
                if old is None and cfg.first_gain and flexible:
                    first_improvement = x.get(pref,0)
                if old is not None:
                    can_move = any(abs(l-u)<=cfg.move for u in moves[p])
                    if not can_move:
                        for g in set(old)|set(x):
                            model.add(old.get(g,0)==x.get(g,0))
                    else:
                        m=model.new_bool_var("")
                        for g,v in old.items():
                            model.add(m >= v-x.get(g,0))
                        model.add(m<=taken)
                        if a==start[p]:
                            model.add_hint(m,int(l in moves[p]))
                        movement[l].append(m)
                        local_moves.append(m)
                        if l not in moves[p]:
                            later_moves.append(m)
                        high=score_at(patient,l)>=4
                        for tag in ("H" if high else "L","P" if high or patient["scores"][0]>=4 else "O"):
                            strata[tag].append(m)
                    model.add(old.get(pref,0)<=x.get(pref,0))
                old=x
                d=taken-x.get(pref,0)
                local_wrong.append((r-l)*d)
                pieces.append((p,l,r,x))
                for h in range(l,r):
                    if h<start[p] or h>=matched[p] or h>=start[p]+patient["service_steps"]:
                        additional.append(d)
                    if h+1 in lock_times and h+1<end:
                        survivor_misses[h+1].append(d)
                        for g,v in x.items():
                            survivor_load[h+1,g].append(v)
                    active_terms[h].append(taken)
                    for g,v in x.items():
                        loads[h,g].append(v)
                    wrong[h].append(d)
            if local_moves:
                model.add(sum(local_moves)<=len(moves[p])*taken)
            if flexible:
                ref_end=min(horizon,start[p]+patient["service_steps"])
                old_d=min(ref_end,matched[p])-start[p]
                model.add(sum(local_wrong)<=(old_d+cfg.rematch)*taken)
            if fair:
                model.add(sum(additional)<=cfg.rematch*taken)
                total_added.extend(additional)
    old = s["initial"]
    bound = Counter()
    for t,step in enumerate(trace):
        model.add(sum(active_terms[t])==len(step["assignment"]))
        model.add(sum(wrong[t])<=step["f"][4])
        model.add(sum(movement[t])<=s["move_budget"])
        if t in lock_times:
            # Every applicant has been admitted in the preceding periods
            # involved in these cuts. All new arrivals must enter.
            assert t>0 and {p for p,q in s["patients"].items() if p not in s["initial"]
                            and q["arrival"]==t}==set(step["new"])
            needs=Counter(s["patients"][p]["zone"] for p in step["new"])
            possible=[]
            for g,count in needs.items():
                number=model.new_int_var(0,count,"")
                model.add_min_equality(number,[count,caps[g]-sum(survivor_load[t,g])])
                possible.append(number)
            model.add(sum(wrong[t])<=sum(survivor_misses[t])+len(step["new"])-sum(possible))
        for g in wards:
            model.add(sum(loads[t,g])<=caps[g])
        for p,b in step["assignment"].items():
            if p in old and b!=old[p]:
                patient=s["patients"][p]
                high=score_at(patient,t)>=4
                bound.update(("H" if high else "L","P" if high or patient["scores"][0]>=4 else "O"))
        old=step["assignment"]
    for tag,terms in strata.items():
        model.add(sum(terms)<=bound[tag])
    total = sum(v for terms in movement.values() for v in terms)
    if fair:
        shifted=sum((start[j]-start[i])*v for (i,j),v in pairs.items())
        # At equal moves minimize positive delay plus added mismatch periods,
        # then the number of newly timed transfers.
        width=1+sum(map(len,moves.values()))
        bound_time=1+len(start)*(cfg.admission+cfg.rematch)
        model.minimize((total*bound_time+shifted+sum(total_added))*width+sum(later_moves))
    else:
        model.minimize(total)
    solver=cp_model.CpSolver()
    solver.parameters.num_search_workers=1
    solver.parameters.random_seed=0
    solver.parameters.linearization_level=2
    solver.parameters.max_time_in_seconds=seconds
    status=solver.solve(model)
    if status not in (cp_model.OPTIMAL,cp_model.FEASIBLE):
        raise AssertionError(solver.status_name(status))
    plans=[{} for _ in trace]
    for p,l,r,x in pieces:
        for g,var in x.items():
            if solver.value(var):
                for t in range(l,r):
                    if p in plans[t]:
                        raise AssertionError("overlapping stays")
                    plans[t][p]=g
    assignment=[]
    prev=s["initial"]
    for v in plans:
        prev=_assign_beds(v,z,{p:b for p,b in prev.items() if p in v})
        assignment.append(prev)
    if fair and status!=cp_model.OPTIMAL:
        raise AssertionError("lexicographic solution not certified")
    return dict(status=solver.status_name(status),moves=solver.value(total),
                bound=solver.value(total) if fair else round(solver.best_objective_bound),pairs=len(pairs),
                cost=round(solver.objective_value),cost_bound=round(solver.best_objective_bound),
                extra=solver.value(sum(total_added)),locks=list(lock_times),
                exchanges=[(p,q) for (p,q),v in pairs.items() if solver.value(v)],
                assignments=assignment,seconds=solver.wall_time)

