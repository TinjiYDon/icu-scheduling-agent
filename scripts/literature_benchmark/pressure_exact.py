"""Exact grouped solver for stability_model and pressure_model snapshots.

Under strict priority all incumbents and above-cutoff patients are mandatory.
The only admission choice is how to fill the remaining places from the cutoff
tie. Within each status, (old zone, preference, forecast) determines every
edge's (moves, mismatch, exposure). Scores need not be equal for mandatory
patients since their *sum* is fixed. Integer class flows lift to people by
partitioning each class. Same-zone incumbents retain their own beds before
all other people are placed into vacant beds in each destination zone.

A matched incumbent leaving its original zone can always be restored. Use
a vacancy in that zone or exchange with an entrant (one must exist in a
full zone since an original occupant left). The entrant is new or already
moving. This strictly decreases moves and cannot increase mismatch, since
the restored person gains one match. Previously restored patients stay put.
This proves the fixing is safe both for D* and for (R,D,H) under D<=U,
even if H increases. It relies on fully interchangeable beds within zones
and no patient-bed prohibitions. Equal-objective choices can diverge later
in a rolling simulation. There is no claim of trajectory equivalence.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from math import ceil

from ortools.graph.python import min_cost_flow
from ortools.sat.python import cp_model

from exact import _assign_beds, _check_input, evaluate, validate
from pressure_model import PressureGuardedPolicy as _PressureReference
from stability_model import GuardedPolicy as _Reference, locked_min_mismatch, priority_cutoff


class _Transport:
    def __init__(self, rows, zones, previous, required, eligible, pressure, forecast, locked):
        capacities = Counter(zones.values())
        self.fixed = {}
        grouped = defaultdict(list)
        for r in rows:
            p = r["pid"]
            if p not in previous and p not in eligible:
                continue
            old = zones[previous[p]] if p in previous else None
            if old is not None and (locked or old == r["zone"]):
                self.fixed[p] = old
                capacities[old] -= 1
                continue
            status = 0 if old is not None else 1 if p in required else 2
            duration = max(1, r["remaining_est_steps"]) if forecast else 0
            grouped[status, old, r["zone"], duration].append(p)
        self.n = min(len(rows), len(zones)) - len(self.fixed)
        self.caps = {g: capacities[g] for g in sorted(capacities) if capacities[g]}
        self.groups = [sorted(grouped[key]) for key in sorted(grouped)]
        self.optional = set()
        self.edges = {}
        self.h_bound = 0
        for i, (status, old, pref, duration) in enumerate(sorted(grouped)):
            if status == 2:
                self.optional.add(i)
            for g in self.caps:
                d = int(g != pref)
                move = int(old is not None and g != old)
                h = d * duration * (100 + pressure.get(g, 0))
                self.edges[i, g] = (move, d, h)
            self.h_bound += len(self.groups[i]) * max(
                (abs(self.edges[i, g][2]) for g in self.caps), default=0)

    def _lift(self, counts):
        selected = self.fixed.copy()
        objective = [0, 0, 0]
        for i, patients in enumerate(self.groups):
            pos = 0
            for g in self.caps:
                amount = counts[i, g]
                for p in patients[pos:pos+amount]:
                    selected[p] = g
                pos += amount
                for j, cost in enumerate(self.edges[i, g]):
                    objective[j] += amount * cost
            if pos > len(patients) or (pos < len(patients) and i not in self.optional):
                raise AssertionError("Invalid flow for patient class")
        return selected, tuple(objective)

    def relaxed(self):
        """Exact lex(D,R,H) with no move cap, or lex(D,H) with all old beds fixed.

        Integral min-cost flow. The tie source supplies exactly the number
        of optional admissions. All other classes supply their full size.
        Each unit traverses one assignment edge and one zone capacity arc.
        """
        if self.n == 0:
            return self.fixed.copy(), (0, 0, 0)
        solver = min_cost_flow.SimpleMinCostFlow()
        tie, sink = len(self.groups), len(self.groups)+1
        dest = {g: i for i, g in enumerate(self.caps, sink+1)}
        supply = self.n
        for i, patients in enumerate(self.groups):
            if i in self.optional:
                solver.add_arc_with_capacity_and_unit_cost(tie, i, len(patients), 0)
            else:
                solver.set_node_supply(i, len(patients))
                supply -= len(patients)
        solver.set_node_supply(tie, supply)
        solver.set_node_supply(sink, -self.n)
        for g, cap in self.caps.items():
            solver.add_arc_with_capacity_and_unit_cost(dest[g], sink, cap, 0)
        # |H| <= h_bound. Any unit change in D dominates all R and H.
        scale = 2*self.h_bound + 1
        arcs = {}
        for (i, g), (move, d, h) in self.edges.items():
            cost = ((self.n+1)*d + move)*scale + h
            arcs[i, g] = solver.add_arc_with_capacity_and_unit_cost(
                i, dest[g], min(len(self.groups[i]), self.caps[g]), cost)
        status = solver.solve()
        if status != solver.OPTIMAL:
            raise RuntimeError(f"Grouped flow not proved optimal: {status}")
        return self._lift({edge: solver.flow(arc) for edge, arc in arcs.items()})

    def constrained(self, max_moves, upper=None):
        """Prove the budget-constrained optimum. Do not accept feasible-only results."""
        model = cp_model.CpModel()
        x = {(i, g): model.new_int_var(0, min(len(self.groups[i]), self.caps[g]), "")
             for i, g in self.edges}
        for i, people in enumerate(self.groups):
            used = sum(x[i, g] for g in self.caps)
            model.add(used <= len(people) if i in self.optional else used == len(people))
        for g, capacity in self.caps.items():
            model.add(sum(x[i, g] for i in range(len(self.groups))) <= capacity)
        model.add(sum(x.values()) == self.n)
        r, d, h = [sum(cost[j]*x[e] for e, cost in self.edges.items() if cost[j])
                   for j in range(3)]
        model.add(r <= max_moves)
        if upper is None:
            primary = (self.n+1)*d + r
        else:
            model.add(d <= upper)
            primary = (self.n+1)*r + d
        model.minimize(primary*(2*self.h_bound+1) + h)
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = 0
        solver.parameters.linearization_level = 2
        solver.parameters.max_time_in_seconds = 10
        status = solver.solve(model)
        if status != cp_model.OPTIMAL:
            raise RuntimeError(f"Grouped integer solve unresolved: {solver.status_name(status)}")
        return self._lift({e: solver.value(v) for e, v in x.items()})


class _Grouped:
    def solve(self, rows, zones, previous, max_moves):
        _check_input(rows, zones, previous, max_moves)
        k, required, eligible, best = priority_cutoff(rows, zones, previous)
        d0 = locked_min_mismatch(rows, zones, previous, k, required, eligible)
        n = min(len(rows), len(zones))
        # With no move cap, old patients become mandatory but freely placed.
        # This gives an exact global lower bound even before solving a flow.
        old = set(previous)
        free_min = (locked_min_mismatch(rows, zones, {}, n, required | old, eligible | old)
                    if max_moves and old and d0 else d0)
        cfg = self.config
        occupied = self.total_occupied + n
        credit = cfg.regret_bp * occupied // 10000
        allowance = cfg.static_allowance
        if allowance is None:
            allowance = min(credit-self.total_regret, ceil(cfg.instant_cap_bp*n/10000))
        extra = {}
        if isinstance(self, _PressureReference):
            triggered = (len(rows) > len(zones) if self.mode == "pressure_queue"
                         else 10*n >= 9*len(zones))
            extra["pressure_protected"] = triggered
            if triggered:
                allowance = 0

        def problem(locked):
            return _Transport(rows, zones, previous, required, eligible, self.pressure,
                              cfg.forecast_tie, locked)

        path = []
        dstar = d0
        if free_min < d0:
            model = problem(False)
            candidate, values = model.relaxed()
            path.append("flow")
            if values[1] != free_min:
                raise AssertionError("Flow and unrestricted matching bound disagree")
            # If the relaxed lex optimum obeys M it is also a constrained
            # optimum. Otherwise certify D* under M by integer optimization.
            if values[0] > max_moves:
                candidate, values = model.constrained(max_moves)
                path.append("bounded")
            dstar = values[1]
        upper = min(d0, dstar+allowance)
        if upper == d0:
            # Zero moves is feasible and dominates every positive move count.
            model = problem(True)
            candidate, values = model.relaxed()
            path.append("locked")
            # The flow objective excludes the constant cost of fixed incumbents.
            constant_d = constant_h = 0
            for r in rows:
                g = model.fixed.get(r["pid"])
                if g is not None and g != r["zone"]:
                    constant_d += 1
                    if cfg.forecast_tie:
                        constant_h += max(1, r["remaining_est_steps"])*(100+self.pressure.get(g, 0))
            values = (0, values[1]+constant_d, values[2]+constant_h)
        elif upper > dstar and values[0] > 1:
            # D*=upper fixes D. Otherwise one move is already minimal
            # whenever R=1 since upper<D0. Only the residual cases need CP.
            candidate, values = model.constrained(max_moves, upper)
            path.append("guarded")

        assignment = _assign_beds(candidate, zones, previous)
        f = evaluate(rows, zones, assignment, previous)
        validate(rows, zones, dict(assignment=assignment, f=f,
                                   waiting=sorted({r["pid"] for r in rows}-set(assignment))),
                 previous, max_moves)
        h = sum(max(1, r["remaining_est_steps"])*(100+self.pressure.get(candidate[r["pid"]], 0))
                for r in rows if r["pid"] in candidate and candidate[r["pid"]] != r["zone"]
                ) if cfg.forecast_tie else 0
        if f[1] != best or not 0 <= dstar <= f[4] <= upper <= d0 or (f[5], f[4], h) != values:
            raise AssertionError("Grouped objective or reconstruction disagreement")
        regret = f[4]-dstar
        total = self.total_regret+regret
        if cfg.static_allowance is None and total > credit:
            raise AssertionError("Cumulative matching budget violated")
        self.total_occupied, self.total_regret = occupied, total
        self.last_audit = dict(priority_optimum=best, locked_mismatch=d0,
                               minimum_mismatch=dstar, mismatch_upper=upper,
                               allowance=allowance, regret=regret, cumulative_regret=total,
                               cumulative_occupied=occupied, cumulative_limit=credit,
                               forecast_cost=h, **extra)
        self.last_stats = dict(path="+".join(path), fixed=len(model.fixed),
                               groups=len(model.groups), arcs=len(model.edges))
        return assignment

    __call__ = solve


class GuardedPolicy(_Grouped, _Reference):
    """Drop-in grouped equivalent for the non-gated policy."""


class PressureGuardedPolicy(_Grouped, _PressureReference):
    """Drop-in grouped equivalent for either pressure gate."""
