"""Trajectory-coupled assignment, with an independent copy of the reference policy.

The shadow contributes only its contemporaneous assignments. Identical admissions
are meaningful when length of stay depends on admission time, not assigned ward.
"""
from collections import Counter
from dataclasses import dataclass
from ortools.sat.python import cp_model
from evaluation import check_assignment
from exact import _assign_beds
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig

GROUPS = ("high", "lower", "protected", "ordinary")


def groups(row):
    return ("high" if row["score"] >= 4 else "lower",
            "protected" if max(row["initial_score"], row["score"]) >= 4 else "ordinary")


@dataclass(frozen=True)
class Rule:
    bp: int = 40
    high_bp: int = 40
    cap: int = 1
    horizon: int = 0
    samples: int = 0
    price: float = .02


def features(plan, old, by, zones):
    v = Counter()
    for i, b in plan.items():
        for g in groups(by[i]):
            v[g,"n"] += 1
            v[g,"move"] += int(i in old and old[i] != b)
            if zones[b] == by[i]["zone"]:
                v[g,"match"] += 1
                v[g,"first"] += int(i not in old)
    return v


def compute_limits(rule, balance, ref, t, terminal):
    result = {}
    for g in GROUPS:
        n = balance[g,"n"] + ref[g,"n"]
        bp = rule.high_bp if g in ("high","protected") else rule.bp
        room = bp*n//10000 + balance[g,"match"]
        result[g] = dict(
            move=ref[g,"move"]+balance[g,"move"],
            first=ref[g,"first"] + max(0, -balance[g,"first"]),
            match=ref[g,"match"]-min(room, rule.cap if t < terminal else 0))
    return result


def solve(by, zones, prev, shadow, M, limits, upper, *, penalty=None):
    """Exact current-stage integer projection. Positive slack is a failed target.

    The physical constraints and admission identity are unconditional. Elastic
    tracking constraints expose an unattainable target instead of hiding failures.
    """
    old = {p: zones[b] for p,b in prev.items()}
    pref = {p: by[p]["zone"] for p in shadow}
    target = {p: zones[b] for p,b in shadow.items()}
    fixed = {p: g for p,g in old.items() if pref[p] == g}
    capacity = Counter(zones.values())
    capacity.subtract(fixed.values())
    wards = sorted(g for g,v in capacity.items() if v)
    people = sorted(shadow.keys()-fixed.keys())
    model = cp_model.CpModel()
    x = {(p,g):model.new_bool_var("") for p in people for g in wards}
    for p in people:
        model.add_exactly_one(x[p,g] for g in wards)
    for g in wards:
        model.add(sum(x[p,g] for p in people) <= capacity[g])
    match = {p: 1 if p in fixed else x.get((p,pref[p]),0) for p in sorted(shadow)}
    move = {p: 1-x[p,old[p]] for p in people if p in prev}
    R = sum(move.values())
    D = len(shadow)-sum(match.values())
    model.add(R<=M)
    soft = []
    def at_least(expr, floor, weight):
        if floor <= 0:
            return
        gap = model.new_int_var(0, len(shadow)+M+10000,"")
        model.add(expr+gap >= floor)
        soft.append(weight*gap)

    at_least(sum(match.values()), len(shadow)-upper, 20)
    for g in GROUPS:
        members = [p for p in match if g in groups(by[p])]
        at_least(sum(match[p] for p in members),limits[g]["match"],5)
        at_least(sum(match[p] for p in members if p not in old),limits[g]["first"],10)
        total = sum(move[p] for p in members if p in move)
        gap = model.new_int_var(0, len(shadow)+M+10000,"")
        model.add(total <= limits[g]["move"]+gap)
        soft.append(gap)
    divergence = sum(1-x.get((p,target[p]),0) for p in people)
    for (p,g), v in x.items():
        model.add_hint(v,int(g==target[p]))
    n = len(shadow)+1
    primary = (sum(soft)*(M+1)+R)*n+D
    secondary = divergence
    if penalty:
        secondary = sum(penalty.get((p,g),0)*v for (p,g),v in x.items())*n + divergence
    scale = n*(1+sum(abs(q) for q in (penalty or {}).values()))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    model.minimize(primary*n+divergence if not penalty else primary)
    if solver.solve(model) != cp_model.OPTIMAL:
        raise AssertionError("uncertified match projection")
    if penalty:
        model.add(primary==solver.value(primary))
        model.minimize(secondary)
        if solver.solve(model) != cp_model.OPTIMAL:
            raise AssertionError("uncertified projected recourse")
    plan = _assign_beds({**fixed, **{p:g for (p,g),v in x.items() if solver.value(v)}}, zones,prev)
    return plan, solver.value(sum(soft))


class Coupled:
    def __init__(self, rule, initial, knots, forecast=None, seed=0, terminal=59):
        self.rule = rule
        self.shadow = dict(initial)
        self.balance = Counter()
        self.occupied = self.regret = 0
        self.knots, self.forecast, self.seed, self.terminal = knots, forecast, seed, terminal
        self.audit = []

    def decide(self, rows, zones, prev, M, shadow, admitted, tick, arrivals):
        by = {r["pid"]:r for r in rows}
        before = {p:self.shadow[p] for p in prev}
        sf = check_assignment(rows,zones,before,M,shadow)
        ref = features(shadow,before,by,zones)
        limits = compute_limits(self.rule,self.balance,ref,tick,self.terminal)
        self.occupied += len(shadow)
        lower = PressureGuardedPolicy(GuardConfig(regret_bp=100), {}, "pressure_queue")
        lower(rows,zones,prev,M)
        dstar = lower.last_audit["minimum_mismatch"]
        upper = min(sf[4] + (self.rule.cap if tick<self.terminal else 0),
                    dstar+self.occupied//100-self.regret)
        aligned = all(zones[prev[p]]==zones[before[p]] for p in prev)
        cost = 0
        if (aligned and not sf[5] and sf[4]<=upper and
            all(limits[g]["move"]>=0 and limits[g]["match"]<=ref[g,"match"]
                and limits[g]["first"]<=ref[g,"first"] for g in GROUPS)):
            plan = _assign_beds({p:zones[b] for p,b in shadow.items()},zones,prev)
        else:
            plan,cost = solve(by,zones,prev,shadow,M,limits,upper)
        f = check_assignment(rows,zones,prev,M,plan)
        if plan.keys()!=shadow.keys() or any(plan[p]!=b and zones[b]==by[p]["zone"] for p,b in prev.items()):
            raise AssertionError("admission or incumbent lock failed")
        v = features(plan,prev,by,zones)
        for g in GROUPS:
            self.balance[g,"n"] += ref[g,"n"]
            self.balance[g,"move"] += ref[g,"move"]-v[g,"move"]
            for k in ("first","match"):
                self.balance[g,k] += v[g,k]-ref[g,k]
        self.regret += max(0,f[4]-dstar)
        self.shadow = dict(shadow)
        self.audit.append(dict(t=tick,slack=cost,delta_r=f[5]-sf[5],delta_d=f[4]-sf[4],
                               dstar=dstar,regret=self.regret,limit=self.occupied//100,
                               divergence=sum(zones[plan[p]]!=zones[shadow[p]] for p in plan),
                               move_over=max(0,max(-self.balance[g,"move"] for g in GROUPS)),
                               first_loss=max(0,max(-self.balance[g,"first"] for g in GROUPS)),
                               match_over=max(0,max(-self.balance[g,"match"]-
                                   self.balance[g,"n"]*(self.rule.high_bp if g in ("high","protected") else self.rule.bp)//10000 for g in GROUPS))))
        return plan

