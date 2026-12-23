"""Waiting-cost optimization with exact admission counts per severity stratum.

Counts at each (current score, initial score >= 4) fix occupancy and raw
priority. At a strict maximum only cutoff-score arrivals can be exchanged.
The reference minimizes R then D under the same matching guard, so R<=Rref
and D<=Dref imply equality for both. Minimize admission cost then exposure
on that face, keeping the exact reference whenever its cost is optimal.

For one exchangeable stratum the existing grouped solve with score loss
zero applies verbatim: treat only its unlocked members as exchangeable.
For simultaneous strata enforce separate counts in the integer zone model.
"""
from collections import Counter, defaultdict
from numbers import Integral
from time import perf_counter

from ortools.sat.python import cp_model

from exact import _assign_beds, _build, evaluate, validate
from pressure_exact import PressureGuardedPolicy
from waiting_model import WaitingPolicy, _improve, _nonnegative, _severe


def _key(r):
    return f"{r['score']}:{int(r.get('initial_score', r['score']) >= 4)}"


def _joint(rows, zones, prev, ref, cost, choices, pressure, forecast, rref, dref, stats):
    """All unlocked cutoff classes are jointly optimized, never sequentially."""
    optional = set.union(*choices.values())
    active = sorted(set(ref) | optional)
    labels = sorted(set(zones.values()))
    model, y, (_, d, r) = _build([rows[p] for p in active], zones, prev, rref)
    model.add(d <= dref)
    admitted = {p: sum(y[p, g] for g in labels) for p in active}
    for p in active:
        if p not in optional and p not in prev:
            model.add(admitted[p] == 1)
    for patients in choices.values():
        model.add(sum(admitted[p] for p in sorted(patients)) == len(patients & ref.keys()))
    w = sum(cost[p]*admitted[p] for p in sorted(optional))
    model.add(w < sum(cost[p] for p in optional if p in ref))
    h = sum(max(1, rows[p]["remaining_est_steps"])*(100+pressure.get(g, 0))*y[p, g]
            for p in active for g in labels if g != rows[p]["zone"]) if forecast else 0
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    stats["joint_patients"] = len(active)
    for i, expr in enumerate((w, h) if forecast else (w,)):
        model.minimize(expr)
        status = solver.solve(model)
        if i == 0 and status == cp_model.INFEASIBLE:
            stats["path"] = "default_infeasible"
            return ref
        if status != cp_model.OPTIMAL:
            raise RuntimeError(f"Stratified optimum unresolved: {solver.status_name(status)}")
        model.add(expr == solver.value(expr))
    stats["path"] = "improved_joint"
    return _assign_beds({p: g for (p,g), var in y.items() if solver.value(var)}, zones, prev)


class StratifiedWaitingPolicy(WaitingPolicy):
    """Strict priority, with protected reference severe admissions from step two."""

    def __init__(self, config, pressure, mode="pressure_queue", severe_guard_steps=2):
        super().__init__(config, pressure, mode, loss_limit=0)
        self.severe_guard_steps = _nonnegative(severe_guard_steps)

    def solve(self, rows, zones, previous, max_moves):
        start = perf_counter()
        base = PressureGuardedPolicy(self.config, self.pressure, self.mode)
        base.total_occupied, base.total_regret = self.total_occupied, self.total_regret
        ref = base(rows, zones, previous, max_moves)
        stats = dict(default_path=base.last_stats["path"], reference_seconds=perf_counter()-start)
        audit = base.last_audit.copy()
        by_id = {r["pid"]: r for r in rows}
        pending = set(by_id)-set(previous)
        new = set(ref)-set(previous)
        severe = {p for p in pending if _severe(by_id[p])}
        protected = {p for p in new & severe if by_id[p].get("wait_steps", 0) >= self.severe_guard_steps}
        if any(not isinstance(by_id[p]["waiting_cost"], Integral) for p in pending):
            raise ValueError("New applicants require integer waiting_cost")
        cost = {p: int(by_id[p]["waiting_cost"]) for p in pending}
        before = sum(cost[p] for p in new)
        rref = sum(ref[p] != b for p, b in previous.items())
        dref = audit["minimum_mismatch"]+audit["regret"]
        pools = defaultdict(set)
        for p in sorted(pending-protected):
            pools[_key(by_id[p])].add(p)
        choices = {k: ids for k, ids in pools.items() if 0 < len(ids & new) < len(ids)}
        stats["exchangeable_strata"] = len(choices)
        if not choices:
            stats["path"] = "default_no_choice"
            assignment = ref
        elif len(choices) == 1:
            ids = next(iter(choices.values()))
            score = by_id[next(iter(ids))]["score"]
            assignment = _improve(by_id, zones, previous, ref, cost, ids, score, 0, None,
                                  self.pressure, self.config.forecast_tie, rref, dref, stats)
        elif all(sum(cost[p] for p in ids & new) == sum(sorted(cost[p] for p in ids)[:len(ids & new)])
                 for ids in choices.values()):
            stats["path"] = "default_bound"
            assignment = ref
        else:
            assignment = _joint(by_id, zones, previous, ref, cost, choices, self.pressure,
                                self.config.forecast_tie, rref, dref, stats)

        f = evaluate(rows, zones, assignment, previous)
        validate(rows, zones, dict(assignment=assignment, f=f, waiting=sorted(set(by_id)-set(assignment))),
                 previous, max_moves)
        taken = set(assignment)-set(previous)
        after = sum(cost[p] for p in taken)
        strata = lambda ids: dict(sorted(Counter(_key(by_id[p]) for p in ids).items()))
        a, b = strata(new), strata(taken)
        if (a != b or not protected <= taken or f[1] != audit["priority_optimum"] or
                f[5] != rref or f[4] != dref or after > before or (after == before and assignment != ref)):
            raise AssertionError("Stratified waiting objective or guard violation")
        h = sum(max(1, by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[bed], 0))
                for p, bed in assignment.items() if by_id[p]["zone"] != zones[bed]) if self.config.forecast_tie else 0
        low = new-severe
        self.total_low_admitted += len(low)
        self.total_occupied, self.total_regret = base.total_occupied, base.total_regret
        audit.update(ref_priority=audit["priority_optimum"], ref_moves=rref, ref_mismatch=dref,
                     ref_forecast_cost=audit["forecast_cost"], ref_waiting_cost=before,
                     priority_served=f[1], raw_loss_score=0, moves=f[5], mismatch=f[4],
                     waiting_cost=after, forecast_cost=h, severe_ref=sorted(new & severe),
                     severe_selected=sorted(taken & severe), severe_equal=True,
                     severe_members_changed=len((taken-new) & severe),
                     severe_strata_ref=strata(new & severe), severe_strata_selected=strata(taken & severe),
                     strata_ref=a, strata_selected=b, severe_guard_steps=self.severe_guard_steps,
                     protected_severe=sorted(protected), severe_guard_ok=True,
                     all_current_severe_admitted=all(by_id[p]["score"] < 4 for p in pending-new),
                     low_cutoff=min((by_id[p]["score"] for p in low), default=None),
                     age_guard_steps=self.age_guard_steps, age_guard_ok=True,
                     loss_limit=0, loss_cap=0, n_low_ref=len(low), loss_budget_bp=self.loss_budget_bp,
                     cumulative_loss_limit=self.total_low_admitted*self.loss_budget_bp//10000,
                     total_low_admitted=self.total_low_admitted, total_score_loss=self.total_score_loss)
        self.last_audit = audit
        self.last_stats = dict(stats, runtime_seconds=perf_counter()-start)
        return assignment

    __call__ = solve
