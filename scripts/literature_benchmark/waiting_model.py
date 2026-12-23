"""Decision-time waiting cost under same-state pressure and priority safeguards.

The original pressure policy supplies the fallback and the ceilings Rref,Dref.
Current or initial score >=4 fixes membership, including rejected applicants.
Ordinary candidates have a fixed admission count. With s the lowest ordinary
reference admission score, losing an applicant above s costs at least score-s
points, and each lower admission costs at least s-score. This follows by
subtracting s from every ordinary score before taking the difference of sums.
We exclude scores below s-1 and force scores above s+loss_cap. With zero cap
the exact reference raw score is preserved.

Matched incumbents may be fixed by the exchange in pressure_exact: a restored
matched patient reduces R and cannot worsen D, admission cost, or score. Each
optional class has identical placement edges, score and age constraints. The
cheapest prefix of any chosen size is therefore optimal. Integer flows lift
to individuals and exact beds. Only strict cost improvements are sought;
proved infeasibility or an attained relaxed lower bound preserves the exact
reference beds. This is a one-decision objective, not a trajectory guarantee.
"""
from collections import Counter, defaultdict
from numbers import Integral
from time import perf_counter

from ortools.sat.python import cp_model

from exact import _assign_beds, evaluate, validate
from pressure_exact import PressureGuardedPolicy


def _nonnegative(x):
    if not isinstance(x, Integral) or x < 0:
        raise ValueError("Expected a nonnegative integer")
    return int(x)


def _severe(r):
    return max(r["score"], r.get("initial_score", r["score"])) >= 4


def _age(r, threshold):
    return threshold is not None and r.get("wait_steps", 0) >= threshold


def _improve(rows, zones, prev, ref, cost, ordinary, cutoff, cap, age_guard, pressure,
             forecast, rmax, dmax, stats):
    forced = set(ref)-set(prev)-ordinary
    optional = set()
    score = {}
    for p in ordinary:
        s = rows[p]["score"]
        if s > cutoff+cap:
            forced.add(p)
        elif s >= cutoff-int(cap > 0):
            optional.add(p)
            score[p] = s
    need = len(ref)-len(prev)-len(forced)
    ref_optional = sum(cost[p] for p in optional if p in ref)
    cheapest = sorted(cost[p] for p in optional)
    if need == 0 or ref_optional == sum(cheapest[:need]):
        stats["path"] = "default_bound"
        return ref

    # All optional admissions are counted exactly once. Subtracting the
    # same cost per admission keeps the optimum and reduces coefficient size.
    offset = cheapest[0]
    target = ref_optional - need*offset
    groups = defaultdict(list)
    fixed = {}
    free = Counter(zones.values())
    for p in set(prev) | forced | optional:
        r = rows[p]
        old = zones[prev[p]] if p in prev else None
        if old is not None and (not rmax or old == r["zone"]):
            fixed[p] = old
            free[old] -= 1
            continue
        kind = 0 if old is not None else 1 if p in forced else 2
        dur = max(1, r["remaining_est_steps"]) if forecast else 0
        key = (kind, old, r["zone"], dur, score.get(p, -1),
               kind == 2 and _age(r, age_guard))
        groups[key].append(p)

    labels = sorted(g for g in free if free[g])
    model = cp_model.CpModel()
    placements = []
    occupancy = defaultdict(list)
    by_score = defaultdict(list)
    aged = defaultdict(list)
    charges, movement, mismatch, exposure = [], [], [], []
    hmax = wait_bound = 0
    for key in sorted(groups):
        kind, old, pref, dur, s, protected = key
        patients = sorted(groups[key], key=lambda p: (cost.get(p, 0), p))
        size = len(patients)
        if kind == 2:
            patients = patients[:need]
        x = {}
        for g in labels:
            v = model.new_int_var(0, min(len(patients), free[g]), "")
            occupancy[g].append(v)
            x[g] = v
            if old is not None and g != old:
                movement.append(v)
            if g != pref:
                mismatch.append(v)
                c = dur*(100+pressure.get(g, 0))
                exposure.append(c*v)
                hmax = max(hmax, c)
        placements.append((patients, x))
        taken = sum(x.values())
        if kind != 2:
            model.add(taken == size)
            continue
        by_score[s].append(taken)
        if protected:
            aged[s].append((taken, size))
        # Distinct admission prices are parallel supply arcs sharing the
        # same zone edges, avoiding one assignment vector per waiting cost.
        supply = []
        for price, count in Counter(cost[p]-offset for p in patients).items():
            y = model.new_int_var(0, count, "")
            supply.append(y)
            charges.append(price*y)
            wait_bound += price*count
        model.add(taken == sum(supply))
    for g, used in occupancy.items():
        model.add(sum(used) <= free[g])
    admitted = {s: sum(exprs) for s, exprs in by_score.items()}
    model.add(sum(admitted.values()) == need)
    ref_score = sum(score[p] for p in optional if p in ref)
    loss = ref_score-sum(s*count for s, count in admitted.items())
    model.add(loss >= 0)
    model.add(loss <= cap)
    # A rejected aged ordinary applicant forbids all lower admissions,
    # including those already forced by severe membership.
    for s, protected in aged.items():
        lower = [count for j, count in admitted.items() if j < s]
        if any(rows[p]["score"] < s for p in forced):
            for expr, count in protected:
                model.add(expr == count)
        elif lower:
            flag = model.new_bool_var("")
            model.add(sum(lower) <= need*flag)
            for expr, count in protected:
                model.add(expr == count).only_enforce_if(flag)

    r = sum(movement)
    old_d = sum(rows[p]["zone"] != g for p, g in fixed.items())
    d = sum(mismatch)
    h = sum(exposure)
    w = sum(charges)
    model.add(r <= rmax)
    model.add(d <= dmax-old_d)
    model.add(w < target)
    # Pin the original priority loss first among equal waiting costs, then
    # R,D,H. Contributions from forced admissions and fixed beds are constant.
    primary = ((loss*(rmax+1)+r)*(dmax+1)+d)
    scale = (cap+1)*(rmax+1)*(dmax+1)
    hs = (len(ref)-len(fixed))*hmax+1
    # Use separately proved stages when a combined objective would be large.
    if (wait_bound+1)*scale*hs < 1 << 45:
        stages = [(w*scale+primary)*hs+h]
    else:
        stages = [w, primary, h]
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    stats.update(groups=len(groups), stages=len(stages), fixed=len(fixed))
    for i, expr in enumerate(stages):
        model.minimize(expr)
        status = solver.solve(model)
        if i == 0 and status == cp_model.INFEASIBLE:
            stats["path"] = "default_infeasible"
            return ref
        if status != cp_model.OPTIMAL:
            raise RuntimeError(f"Waiting optimum unresolved: {solver.status_name(status)}")
        if i+1 < len(stages):
            model.add(expr == solver.value(expr))

    selected = fixed.copy()
    for patients, x in placements:
        pos = 0
        for g, v in x.items():
            end = pos+solver.value(v)
            for p in patients[pos:end]:
                selected[p] = g
            pos = end
    if sum(cost[p]-offset for p in optional if p in selected) != solver.value(w):
        raise AssertionError("Admission prefix lift disagrees with optimal cost")
    stats["path"] = "improved"
    return _assign_beds(selected, zones, prev)


class WaitingPolicy(PressureGuardedPolicy):
    """One instance per trajectory. For snapshot replay restore all four totals."""

    def __init__(self, config, pressure, mode="pressure_queue", loss_limit=0,
                 age_guard_steps=6, loss_budget_bp=1500):
        super().__init__(config, {g: _nonnegative(v) for g, v in pressure.items()}, mode)
        self.loss_limit = _nonnegative(loss_limit)
        self.age_guard_steps = None if age_guard_steps is None else _nonnegative(age_guard_steps)
        self.loss_budget_bp = None if loss_budget_bp is None else _nonnegative(loss_budget_bp)
        self.total_score_loss = self.total_low_admitted = 0

    def solve(self, rows, zones, previous, max_moves):
        start = perf_counter()
        base = PressureGuardedPolicy(self.config, self.pressure, self.mode)
        base.total_occupied, base.total_regret = self.total_occupied, self.total_regret
        ref = base(rows, zones, previous, max_moves)
        ref_time = perf_counter()-start
        audit = base.last_audit.copy()
        by_id = {r["pid"]: r for r in rows}
        pending = set(by_id)-set(previous)
        severe = {p for p in pending if _severe(by_id[p])}
        low = pending-severe
        new = set(ref)-set(previous)
        exchange = new & low
        count = len(exchange)
        cutoff = min((by_id[p]["score"] for p in exchange), default=None)
        clear = all(by_id[p]["score"] < 4 for p in pending-new)
        cumulative_low = self.total_low_admitted+count
        limit = None if self.loss_budget_bp is None else cumulative_low*self.loss_budget_bp//10000
        cap = min(self.loss_limit, count) if clear else 0
        if limit is not None:
            cap = min(cap, limit-self.total_score_loss)
        if cap < 0:
            raise ValueError("Past score losses exceed accumulated budget")
        if any(not isinstance(by_id[p]["waiting_cost"], Integral) for p in pending):
            raise ValueError("New applicants require integer waiting_cost")
        cost = {p: int(by_id[p]["waiting_cost"]) for p in pending}
        before = sum(cost[p] for p in new)
        rref = sum(ref[p] != b for p, b in previous.items())
        dref = audit["minimum_mismatch"]+audit["regret"]
        stats = dict(default_path=base.last_stats["path"], reference_seconds=ref_time)
        if not count or not low-new:
            stats["path"] = "default_no_choice"
            assignment = ref
        else:
            assignment = _improve(by_id, zones, previous, ref, cost, low, cutoff, cap, self.age_guard_steps,
                                  self.pressure, self.config.forecast_tie, rref, dref, stats)
        f = evaluate(rows, zones, assignment, previous)
        validate(rows, zones, dict(assignment=assignment, f=f, waiting=sorted(set(by_id)-set(assignment))),
                 previous, max_moves)
        taken = set(assignment)-set(previous)
        after = sum(cost[p] for p in taken)
        loss = (audit["priority_optimum"]-f[1])//100
        min_score = min((by_id[p]["score"] for p in taken), default=13)
        age_ok = not any(_age(by_id[p], self.age_guard_steps) and by_id[p]["score"] > min_score
                         for p in low-taken)
        if (not age_ok or taken & severe != new & severe or len(taken & low) != count or
                any(by_id[p]["score"] < cutoff-1 for p in taken & low) or
                not 0 <= loss <= cap or f[5] > rref or f[4] > dref or
                after > before or (after == before and assignment != ref)):
            raise AssertionError("Waiting policy violated a higher-level safeguard")
        h = sum(max(1, by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b], 0))
                for p, b in assignment.items() if by_id[p]["zone"] != zones[b]) if self.config.forecast_tie else 0
        regret = max(0, f[4]-audit["minimum_mismatch"])
        cumulative_regret = self.total_regret+regret
        if cumulative_regret > audit["cumulative_limit"]:
            raise AssertionError("Cumulative mismatch budget exceeded")
        self.total_occupied = base.total_occupied
        self.total_regret = cumulative_regret
        self.total_low_admitted = cumulative_low
        self.total_score_loss += loss
        audit.update(ref_priority=audit["priority_optimum"], ref_moves=rref, ref_mismatch=dref,
                     ref_forecast_cost=audit["forecast_cost"], ref_waiting_cost=before,
                     priority_served=f[1], raw_loss_score=loss, moves=f[5], mismatch=f[4],
                     waiting_cost=after, forecast_cost=h, severe_ref=sorted(new & severe),
                     severe_selected=sorted(taken & severe), severe_equal=True,
                     all_current_severe_admitted=clear, low_cutoff=cutoff,
                     age_guard_steps=self.age_guard_steps, age_guard_ok=age_ok,
                     loss_limit=self.loss_limit, loss_cap=cap, n_low_ref=count,
                     loss_budget_bp=self.loss_budget_bp, cumulative_loss_limit=limit,
                     total_low_admitted=cumulative_low, total_score_loss=self.total_score_loss,
                     regret=regret, cumulative_regret=cumulative_regret)
        self.last_audit = audit
        self.last_stats = dict(stats, runtime_seconds=perf_counter()-start)
        return assignment

    __call__ = solve
