"""Two anticipatory ICU adapters on the same observations as the rolling policies.

Vancroonenburg et al. (2016), doi:10.1007/s10479-013-1478-1, motivates
planning future admissions in a time-indexed ILP. Here a single forecast
supplies requests and lengths of stay in place of known planned admissions.
A transfer at the current decision is allowed. Each chosen ward then stays
fixed within the forecast, with replanning at the next actual observation.
The objective is mismatch over predicted stays (including terminal residual
for admitted patients) + c times current transfers. No gender/room terms.

Bertsimas & Pauphilet (2024), doi:10.1287/mnsc.2023.4933, motivates linking
individual decisions to future ward flows. This ICU simplification minimizes
the equally weighted sample average sum of pending W/1000 + mismatches +
c times transfers per period. Future occupancy is pooled by preference and
discharge time. Only the root is shared, so recourse sees the rest of each
sample path. This is two-stage stochastic programming, not the authors'
multistage robust model, affine decision rules, or hospital-wide weekly layer.

Each forecast step fills as many beds as possible under strict current W.
A start at t occupies [t,t+service_steps), even when admission was delayed.
Current incumbents have already started their clocks. Movement is counted
on actual root beds and as minimum necessary zone changes in future cohorts.
No pressure gating, cumulative regret or action-frontier filter is used.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from time import perf_counter

from ortools.sat.python import cp_model

from evaluation import check_assignment, score_at
from exact import _assign_beds, _check_input
from stability_model import priority_cutoff


def _cohorts(rows, zones, prev, paths, tick, admitted, hifo):
    """Exactly pool root patients indistinguishable for all sampled costs and flows."""
    ids = {r["pid"] for r in rows}
    end = paths[0]["horizon"]
    for path in paths:
        if (path["root_tick"] != tick or path["horizon"] != end or end <= tick
                or path["initial"] != prev or any(path["admitted"][p] != admitted[p] for p in prev)
                or {p for p, x in path["patients"].items() if x["arrival"] <= tick} != ids):
            raise ValueError("Forecast does not start at the observed state")
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda r: r["pid"]):
        p = row["pid"]
        old = zones[prev[p]] if p in prev else None
        spent = tick - admitted[p] if p in prev else 0
        signature = []
        for path in paths:
            person = path["patients"][p]
            d = person["service_steps"] - spent
            if (spent < 0 or d <= 0 or person["zone"] != row["zone"]
                    or score_at(person, tick) != row["score"]):
                raise ValueError("Future path contradicts observed patient information")
            scores = () if p in prev else tuple(score_at(person,t) for t in range(tick,end))
            signature.append((min(end-tick,d) if hifo else d, scores))
        groups[old,row["zone"],tuple(signature)].append(p)
    return groups


class _Plan:
    """Integer counts with a complete feasible hint, including recourse variables."""
    def __init__(self, zones, M, hifo, move_cost):
        self.model = cp_model.CpModel()
        self.wards = sorted(set(zones.values()))
        self.caps = Counter(zones.values())
        self.beds = len(zones)
        self.M = M
        self.hifo = hifo
        self.move_cost = move_cost

    def var(self, upper, hint):
        v = self.model.new_int_var(0, upper, "")
        self.model.add_hint(v, hint)
        return v

    def capacity(self, flows):
        for g in self.wards:
            self.model.add(sum(v[g] for v in flows) <= self.caps[g])

    def allocate(self, upper, wanted, pref, free):
        """Greedily fill preferred ward first for the warm start only."""
        hint = dict.fromkeys(self.wards,0)
        for g in sorted(self.wards, key=lambda g:g!=pref):
            take = min(wanted,free[g])
            hint[g] = take
            free[g] -= take
            wanted -= take
        if wanted:
            raise AssertionError("Invalid greedy occupancy")
        return {g:self.var(min(upper,self.caps[g]),hint[g]) for g in self.wards}, hint

    def root(self, groups, k, required, eligible, fallback):
        self.forced = eligible if len(eligible) == k else required
        root = {}
        starts, moves = [], []
        for key, people in groups.items():
            old, pref, _ = key
            if old is None and people[0] not in eligible:
                continue
            hint = Counter(fallback[p] for p in people if p in fallback)
            x = {g:self.var(min(len(people),self.caps[g]),hint[g]) for g in self.wards}
            root[key] = x,hint
            if old is not None:
                self.model.add(sum(x.values()) == len(people))
                moves.append(len(people)-x[old])
            else:
                self.model.add(sum(x.values()) <= len(people))
                if people[0] in self.forced:
                    self.model.add(sum(x.values()) == len(people))
                starts.extend(x.values())
        self.model.add(sum(starts) == k)
        self.model.add(sum(moves) <= self.M)
        self.capacity([x for x,_ in root.values()])
        return root, sum(moves)

    def transfers(self, live):
        """Pool exchangeable patients by (preference,release). Total downward
        changes in ward counts equal actual relocations under maximum retention.
        """
        grouped = defaultdict(list)
        for pref,end,x,hint in live:
            grouped[pref,end].append((x,hint))
        moves, updated = [], []
        for (pref,end), entries in grouped.items():
            old = {g:sum(x[g] for x,_ in entries) for g in self.wards}
            hint = {g:sum(h[g] for _,h in entries) for g in self.wards}
            new = {g:self.var(self.caps[g],hint[g]) for g in self.wards}
            self.model.add(sum(new.values()) == sum(old.values()))
            for g in self.wards:
                out = self.var(min(self.caps[g],self.M),0)
                self.model.add_max_equality(out, [0,old[g]-new[g]])
                moves.append(out)
            updated.append((pref,end,new,hint))
        self.model.add(sum(moves) <= self.M)
        return updated,sum(moves)

    def recourse(self, s, path, tick, groups, root, root_moves):
        end = path["horizon"]
        cost = self.move_cost * 10 * root_moves
        live = []
        waiting = defaultdict(list)
        # A currently guaranteed admission occupies a slot until discharge.
        # A definitely pending request whose earliest possible discharge is
        # after t must still be waiting or occupying a bed at t. At a given
        # score, if these higher priorities exhaust capacity, no lower score
        # can start. This filter does not require a prediction of tie choices.
        slots = {t:self.beds for t in range(tick+1,end)}
        higher = {t:Counter() for t in slots}
        for key,people in groups.items():
            old,pref,signature = key
            duration,scores = signature[s]
            for t in slots:
                if old is not None or people[0] in self.forced:
                    if tick+duration > t:
                        slots[t] -= len(people)
                elif key not in root and tick+1+duration > t:
                    higher[t][scores[t-tick]] += len(people)
        for key,people in groups.items():
            old,pref,signature = key
            duration,scores = signature[s]
            if key in root:
                x,hint = root[key]
                live.append((pref,tick+duration,x,hint))
            if old is None and people[0] not in self.forced:
                left = len(people) - (sum(x.values()) if key in root else 0)
                hinted = len(people) - (sum(hint.values()) if key in root else 0)
                if self.hifo:
                    cost += (10+scores[0]) * left
                waiting[tick,pref,duration,scores].append((left,hinted,len(people)))
        for person in path["patients"].values():
            arrival = person["arrival"]
            if tick < arrival < end:
                duration = person["service_steps"]
                if duration <= 0:
                    raise ValueError("Nonpositive forecast service duration")
                if self.hifo:
                    duration = min(end-arrival,duration)
                scores = tuple(score_at(person,t) for t in range(arrival,end))
                for t in range(arrival,min(end,arrival+duration)):
                    higher[t][scores[t-arrival]] += 1
                waiting[arrival,person["zone"],duration,scores].append((1,1,1))
        pending = {key:(sum(x for x,_,_ in entries),sum(h for _,h,_ in entries),
                        sum(n for _,_,n in entries)) for key,entries in waiting.items()}
        for t in range(tick,end):
            if t > tick:
                live = [item for item in live if item[1] > t]
                # Last-step transfers can improve at most two matches per
                # move (restore each incumbent, displacing at most one entrant).
                if self.hifo and self.M and live and (t+1<end or self.move_cost<2):
                    live,moves = self.transfers(live)
                    cost += self.move_cost * 10 * moves
                free = self.caps.copy()
                for _,_,_,hint in live:
                    free.subtract(hint)
                available = self.beds-sum(sum(x.values()) for _,_,x,_ in live)
                buckets = defaultdict(list)
                for key in pending:
                    arrival,_,_,scores = key
                    if arrival <= t:
                        buckets[scores[t-arrival]].append(key)
                cumulative = []
                starts = []
                guaranteed = 0
                for score in sorted(buckets,reverse=True):
                    if guaranteed >= slots[t]:
                        if self.hifo:
                            cost += (10+score)*sum(pending[key][0] for key in buckets[score])
                        continue
                    guaranteed += higher[t][score]
                    for key in buckets[score]:
                        arrival,pref,duration,_ = key
                        left,hinted,upper = pending[key]
                        take = min(sum(free.values()),hinted)
                        x,hint = self.allocate(upper,take,pref,free)
                        amount = sum(x.values())
                        self.model.add(amount <= left)
                        cumulative.append(left)
                        starts.append(amount)
                        pending[key] = (left-amount,hinted-take,upper)
                        live.append((pref,t+duration,x,hint))
                        if self.hifo:
                            cost += (10+score)*(left-amount)
                    # At each descending score prefix, admit exactly the
                    # smaller of remaining capacity and all eligible demand.
                    self.model.add_min_equality(sum(starts), [available,sum(cumulative)])
                self.capacity([x for _,_,x,_ in live])
            for pref,release,x,_ in live:
                periods = release-t if t == end-1 and not self.hifo else 1
                cost += 10*periods*sum(v for g,v in x.items() if g != pref)
        return cost


def solve_anticipatory(rows,zones,prev,M,paths,*,tick,admitted,move_cost=None,
                       mode="vanc",time_limit=0.2):
    """Return only the implementable root, plus a solver audit in average cost units.

    time_limit caps CP-SAT search, not Python model construction. UNKNOWN
    returns the same legal maximum-priority no-transfer assignment used as
    hint, marked as a fallback without claiming a solver incumbent.
    """
    start = perf_counter()
    _check_input(rows,zones,prev,M)
    if mode not in ("vanc","hifo") or not paths or time_limit < 0:
        raise ValueError("Invalid planning mode, paths or time limit")
    hifo = mode=="hifo"
    paths = paths if hifo else paths[:1]
    if move_cost is None:
        move_cost = 3 if hifo else 36
    if not isinstance(move_cost,int) or move_cost < 0:
        raise ValueError("Transfer cost must be a nonnegative integer")
    groups = _cohorts(rows,zones,prev,paths,tick,admitted,hifo)
    k, required, eligible, best = priority_cutoff(rows,zones,prev)
    fallback = {p:zones[b] for p,b in prev.items()}
    free = Counter(zones.values())
    free.subtract(fallback.values())
    order = sorted((r for r in rows if r["pid"] not in prev),key=lambda r:(-r["W"],r["pid"]))[:k]
    for row in sorted(order,key=lambda r:free[r["zone"]]==0):
        g = row["zone"]
        if not free[g]:
            g = next(g for g in sorted(free) if free[g])
        fallback[row["pid"]] = g
        free[g] -= 1
    plan = _Plan(zones,M,hifo,move_cost)
    root,moves = plan.root(groups,k,required,eligible,fallback)
    plan.model.minimize(sum(plan.recourse(s,w,tick,groups,root,moves) for s,w in enumerate(paths)))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.linearization_level = 2
    solver.parameters.cp_model_probing_level = 0
    solver.parameters.symmetry_level = 0
    solver.parameters.max_presolve_iterations = 1
    code = solver.solve(plan.model)
    solved = code in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    if solved:
        selected = {}
        for key,(x,_) in root.items():
            pos = 0
            for g,v in x.items():
                count = solver.value(v)
                selected.update(dict.fromkeys(groups[key][pos:pos+count],g))
                pos += count
    elif code == cp_model.UNKNOWN:
        selected = fallback
    else:
        raise RuntimeError(f"Invalid forecast ILP: {solver.status_name(code)} {plan.model.validate()}")
    assignment = _assign_beds(selected,zones,prev)
    f = check_assignment(rows,zones,prev,M,assignment)
    if f[1]!=best or (solved and f[5]!=solver.value(moves)):
        raise AssertionError("Root priority or transfer count disagreement")
    scale = 10*len(paths)
    return assignment,dict(mode=mode,status=solver.status_name(code),fallback=not solved,
                           optimal=code==cp_model.OPTIMAL,feasible=code==cp_model.FEASIBLE,
                           objective=solver.objective_value/scale if solved else None,
                           bound=solver.best_objective_bound/scale if solved else None,
                           move_cost=move_cost,paths=len(paths),priority_optimum=best,
                           seconds=perf_counter()-start,solver_seconds=solver.wall_time)
