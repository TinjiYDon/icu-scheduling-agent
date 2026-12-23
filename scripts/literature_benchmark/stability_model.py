"""Priority-protected rolling matching budget and forecast-aware tie breaking.

All guarantees are conditional on the current state and homogeneous-zone bed
model. The cumulative budget controls regret against each policy's own
statewise minimum mismatch, not the realized trajectory of another policy.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from math import ceil

from ortools.sat.python import cp_model

from exact import _assign_beds, _build, evaluate, validate


def priority_cutoff(rows, zones, previous):
    waiting = sorted((r for r in rows if r["pid"] not in previous), key=lambda r: -r["W"])
    k = min(len(waiting), len(zones) - len(previous))
    cutoff = waiting[k - 1]["W"] if k else None
    required = {r["pid"] for r in waiting if cutoff is not None and r["W"] > cutoff}
    eligible = {r["pid"] for r in waiting if cutoff is not None and r["W"] >= cutoff}
    best = sum(r["W"] for r in rows if r["pid"] in previous) + sum(r["W"] for r in waiting[:k])
    return k, required, eligible, best


def locked_min_mismatch(rows, zones, previous, k, required, eligible):
    """Exact maximum preferred placements under strict priority and no moves."""
    free = Counter(zones.values())
    free.subtract(zones[b] for b in previous.values())
    by_id = {r["pid"]: r for r in rows}
    needed = Counter(by_id[p]["zone"] for p in required)
    tied = Counter(by_id[p]["zone"] for p in eligible - required)
    mandatory_matches = sum(min(free[g], needed[g]) for g in free)
    tie_capacity = sum(min(tied[g], max(0, free[g] - needed[g])) for g in free)
    matched = mandatory_matches + min(k - len(required), tie_capacity)
    old_mismatch = sum(zones[b] != by_id[p]["zone"] for p, b in previous.items())
    return old_mismatch + k - matched


@dataclass(frozen=True)
class GuardConfig:
    regret_bp: int = 0
    static_allowance: int | None = None
    instant_cap_bp: int = 250
    forecast_tie: bool = True


class GuardedPolicy:
    """One policy instance per trajectory, with an auditable mismatch budget."""

    def __init__(self, config, pressure):
        if not 0 <= config.regret_bp <= 10000 or config.instant_cap_bp < 0:
            raise ValueError("Invalid matching budget")
        if config.static_allowance is not None and config.static_allowance < 0:
            raise ValueError("Invalid static allowance")
        self.config = config
        self.pressure = dict(pressure)
        self.total_occupied = 0
        self.total_regret = 0
        self.last_audit = None

    def solve(self, rows, zones, previous, max_moves):
        k, required, eligible, best = priority_cutoff(rows, zones, previous)
        # Lower-priority waiting patients cannot enter any strict-optimum solution.
        active = [r for r in rows if r["pid"] in previous or r["pid"] in eligible]
        model, y, (raw, mismatch, moves) = _build(active, zones, previous, max_moves)
        labels = sorted(set(zones.values()))
        for p in sorted(required):
            model.add(sum(y[p, g] for g in labels) == 1)
        model.add(raw == best)
        d0 = locked_min_mismatch(rows, zones, previous, k, required, eligible)
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = 0
        solver.parameters.max_time_in_seconds = 10

        def minimize(expr):
            model.minimize(expr)
            status = solver.solve(model)
            if status != cp_model.OPTIMAL:
                raise RuntimeError(f"Guarded ICU model unresolved: {solver.status_name(status)}")
            return solver.value(expr)

        # If no move is available, the analytic locked optimum is exact.
        dstar = minimize(mismatch) if max_moves and previous else d0
        if not 0 <= dstar <= d0:
            raise AssertionError("Invalid statewise matching optima")
        n = min(len(rows), len(zones))
        cumulative_limit = (self.config.regret_bp * (self.total_occupied + n)) // 10000
        if self.config.static_allowance is None:
            credit = cumulative_limit - self.total_regret
            cap = ceil(self.config.instant_cap_bp * n / 10000)
            allowance = min(credit, cap)
        else:
            allowance = self.config.static_allowance
        upper = min(d0, dstar + allowance)
        model.add(mismatch <= upper)

        # Lexicographic objective: fewest moves; least count mismatch; among
        # those optima, low expected mismatch exposure and opportunity cost.
        # All lower-order terms have a rigorously bounded integer range.
        exposure_terms = []
        exposure_bound = 0
        if self.config.forecast_tie:
            for r in active:
                remaining = max(1, r["remaining_est_steps"])
                costs = {g: remaining * (100 + self.pressure.get(g, 0))
                         for g in labels if g != r["zone"]}
                exposure_bound += max(costs.values(), default=0)
                exposure_terms.extend(cost * y[r["pid"], g] for g, cost in costs.items())
        exposure = sum(exposure_terms)
        scale = exposure_bound + 1
        minimize(((n + 1) * moves + mismatch) * scale + exposure)
        selected = {p: g for (p, g), var in y.items() if solver.value(var)}
        assignment = _assign_beds(selected, zones, previous)
        f = evaluate(rows, zones, assignment, previous)
        validate(rows, zones, {"assignment": assignment, "f": f,
                               "waiting": sorted({r["pid"] for r in rows} - set(assignment))}, previous, max_moves)
        if f[1] != best or f[4] > upper or f[4] < dstar:
            raise AssertionError("Priority or matching guard violated")
        if f[4] != solver.value(mismatch) or f[5] != solver.value(moves):
            raise AssertionError("Model/bed reconstruction disagreement")
        regret = f[4] - dstar
        self.total_occupied += n
        self.total_regret += regret
        if self.config.static_allowance is None and self.total_regret > cumulative_limit:
            raise AssertionError("Cumulative matching budget violated")
        self.last_audit = dict(priority_optimum=best, locked_mismatch=d0, minimum_mismatch=dstar,
                               mismatch_upper=upper, allowance=allowance, regret=regret,
                               cumulative_regret=self.total_regret, cumulative_occupied=self.total_occupied,
                               cumulative_limit=cumulative_limit,
                               forecast_cost=solver.value(exposure) if exposure_terms else 0)
        return assignment

    __call__ = solve
