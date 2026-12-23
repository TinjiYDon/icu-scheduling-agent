"""Exact accelerators for the archived place300_dyn4 research policy.

Bind dependencies in private function namespaces, never patch the reference
modules. Only decision-local caches are used. The original and accelerated
policies can run in either order in the same Python process.
"""
from collections import Counter, defaultdict, deque
from types import FunctionType

import multistage_policy_v2 as v2
from clinical_los_policy import ClinicalRosterPolicy
from proactive_refinement_policy import ProactivePolicy
from pressure_exact import PressureGuardedPolicy
from waiting_model import WaitingPolicy

from certified_placement import solve_final
from certified_waiting import certified_improve


def bind(fn, **dependencies):
    """Reuse the exact frozen control flow, including nested rollout functions."""
    if not dependencies.keys() <= fn.__globals__.keys():
        raise ValueError("Unknown dependency for "+fn.__qualname__)
    result = FunctionType(fn.__code__, {**fn.__globals__, **dependencies}, fn.__name__,
                          fn.__defaults__, fn.__closure__)
    result.__kwdefaults__ = fn.__kwdefaults__
    return result


def lift(selected, zones, previous):
    plan = {p:b for p,b in previous.items() if selected[p] == zones[b]}
    occupied = set(plan.values())
    free = defaultdict(deque)
    for b,g in sorted(zones.items()):
        if b not in occupied:
            free[g].append(b)
    for p,g in sorted(selected.items()):
        if p not in plan:
            plan[p] = free[g].popleft()
    return dict(sorted(plan.items()))


class FastPressure(PressureGuardedPolicy):
    solve = bind(PressureGuardedPolicy.solve, _assign_beds=lift)
    __call__ = solve


class CertifiedWaiting(WaitingPolicy):
    solve = bind(WaitingPolicy.solve, _improve=certified_improve, PressureGuardedPolicy=FastPressure)
    __call__ = solve


class DecisionCache:
    """Only shared within one root decision: common zones, pressure, forecast."""
    def __init__(self, counters):
        self.stats = counters
        self.clear()

    def clear(self):
        self.charges = {}
        self.results = {}

    def legacy_cost(self, rows, prev, admitted, tick, forecast, zones, arrivals):
        # The legacy forecast sees service age and presence but not bed identity.
        key = (tick, tuple(arrivals[-6:]), tuple(
            (r["pid"],r["zone"],r["score"],r["initial_score"],r["wait_steps"],
             admitted[r["pid"]] if r["pid"] in prev else None) for r in rows))
        if key in self.charges:
            self.stats["price_reuse"] += 1
            for row,charge in zip(rows,self.charges[key]):
                row["waiting_cost"] = charge
        else:
            v2.legacy_waiting_cost(rows,prev,admitted,tick,forecast,zones,arrivals)
            self.charges[key] = tuple(r["waiting_cost"] for r in rows)

    def improve(self, rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,pressure,
                forecast,rmax,dmax,stats):
        # Fixed patients have no variable edges. Their only contributions to
        # this subproblem are occupied capacities and a constant mismatch.
        fixed = {p:zones[b] for p,b in prev.items() if not rmax or rows[p]["zone"]==zones[b]}
        available = tuple(sorted(Counter(fixed.values()).items()))
        budget = dmax-sum(g!=rows[p]["zone"] for p,g in fixed.items())
        old = tuple(sorted((p,zones[prev[p]],rows[p]["zone"],rows[p]["remaining_est_steps"])
                           for p in prev.keys()-fixed.keys()))
        pool = tuple((p,r["zone"],r["score"],r["remaining_est_steps"],r["wait_steps"],
                      cost[p],p in ordinary,p in ref) for p,r in rows.items() if p not in prev)
        key = (available,budget,old,pool,cutoff,cap,age_guard,forecast,rmax,dmax)
        if key in self.results:
            self.stats["solve_reuse"] += 1
            selection,path = self.results[key]
            stats.update(certificate="solve_reuse",path=path)
            return ref if selection is None else lift({**fixed,**selection},zones,prev)
        plan = certified_improve(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,pressure,
                                 forecast,rmax,dmax,stats)
        self.stats[stats["certificate"]] += 1
        selection = None if plan==ref else {p:zones[b] for p,b in plan.items() if p not in fixed}
        self.results[key] = selection,stats["path"]
        return plan


class _Clinical(ClinicalRosterPolicy):
    def decide(self,*args,**kwargs):
        return self._clinical(self,*args,**kwargs)


class CertifiedPolicy(ProactivePolicy, _Clinical):
    """Same decisions as place300_dyn4, including the original tie rule."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.certificates = Counter()
        self.cache = DecisionCache(self.certificates)

        class LocalWaiting(CertifiedWaiting):
            solve = bind(WaitingPolicy.solve, _improve=self.cache.improve,
                         PressureGuardedPolicy=FastPressure)
            __call__ = solve

        factory = bind(v2.waiting_policy, WaitingPolicy=LocalWaiting)
        lookahead = bind(v2.rollout, waiting_policy=factory, legacy_waiting_cost=self.cache.legacy_cost)
        self._clinical = bind(ClinicalRosterPolicy.decide, waiting_policy=factory, rollout=lookahead)
        self._decide = bind(ProactivePolicy.decide, solve_proactive=self._final)

    def _final(self,*args,**kwargs):
        return solve_final(self.last_audit,self.certificates,*args,**kwargs)

    def decide(self,*args,**kwargs):
        try:
            return self._decide(self,*args,**kwargs)
        finally:
            self.cache.clear()

