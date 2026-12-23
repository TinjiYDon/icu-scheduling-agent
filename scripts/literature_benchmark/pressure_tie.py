"""Fourth-level, observable tie costs for the exact pressure policy.

Only cutoff admissions contribute L (tie_los_steps or estimated remaining
steps) and A (visible wait steps). P counts repeat moves, once per mover.
The first seven rules minimize L, -A, L-A, P, L+P, L+10P+F, L+10P+C.
The final two sum overflow_cost or overflow_cost+release_cost exclusively
on mismatched cutoff admissions. Both input fields default to zero.
Over mismatched placements, F sums horizon_cost * (1+pressure[g]//100)
and C sums horizon_cost * correction_risk. horizon_cost defaults to L's
per-patient predictor and correction_risk to one. Use consistent units when
supplying predictors. These are decision-time proxies, never realized LOS.

The exchange proof in pressure_exact still applies: restoring a matched
incumbent cannot worsen D and strictly reduces R before H or T matters.
For fixed class destination counts all edge coefficients are identical
except admission cost. Parallel supply arcs pick the cheapest required
prefix within a cutoff class; exchanging any more expensive member proves
optimality. Oldest first then ID resolves ties *within* that prefix. No
patient assignment or trajectory equivalence to the original is implied.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from numbers import Integral

from ortools.graph.python import min_cost_flow
from ortools.sat.python import cp_model

from exact import _assign_beds, _check_input, evaluate, validate
from pressure_exact import PressureGuardedPolicy
from stability_model import locked_min_mismatch, priority_cutoff


TIE_RULES = ("short", "fifo", "short_fifo", "repeat", "short_repeat", "lookahead",
             "correction", "overflow", "overflow_release")


def _nat(value):
    if type(value) is int and value >= 0:
        return value
    if not isinstance(value, Integral) or value < 0:
        raise ValueError("Expected a nonnegative integer decision-time predictor")
    return int(value)


class _Transport:
    """Class-to-zone network with arcs (u,v,capacity,R,D,H,T)."""

    def __init__(self, records, zones, n, q, pressure, locked):
        caps = Counter(zones.values())
        self.fixed = {}
        groups = defaultdict(list)
        self.constant = [0, 0, 0, 0]
        for p, key, admission, age in records:
            status, old, pref, dur, repeat, risk, future = key
            if old is not None and (locked or old == pref):
                self.fixed[p] = old
                caps[old] -= 1
                if old != pref:
                    self.constant[1] += 1
                    self.constant[2] += dur*(100+pressure.get(old, 0))
                    self.constant[3] += risk + future*(1+pressure.get(old, 0)//100)
            else:
                groups[key].append((admission, -age, p))
        self.n = n-len(self.fixed)
        self.people = []
        self.routes = []
        self.arcs = []
        self.supply = [q, -self.n]
        targets = {}
        for g, cap in sorted(caps.items()):
            if cap:
                targets[g] = len(self.supply)
                self.arcs.append((len(self.supply), 1, cap, 0, 0, 0, 0))
                self.supply.append(0)
        max_h = max_t = 0
        lo = hi = 0
        for key in sorted(groups):
            status, old, pref, dur, repeat, risk, future = key
            people = sorted(groups[key])
            node = len(self.supply)
            if status == 2:
                people = people[:q]
                self.supply.append(0)
                # Admission costs are independent of the destination. Keep
                # age differences on parallel arcs, not extra patient classes.
                for cost, count in Counter(v[0] for v in people).items():
                    self.arcs.append((0, node, count, 0, 0, 0, cost))
                    lo, hi = min(lo, cost), max(hi, cost)
            else:
                self.supply.append(len(people))
            self.people.append([v[2] for v in people])
            routes = []
            for g, dest in targets.items():
                r = int(old is not None and old != g)
                d = int(g != pref)
                h = d*dur*(100+pressure.get(g, 0))
                t = r*repeat + d*(risk + future*(1+pressure.get(g, 0)//100))
                max_h, max_t = max(max_h, h), max(max_t, t)
                routes.append((g, len(self.arcs)))
                self.arcs.append((node, dest, min(caps[g], len(people)), r, d, h, t))
            self.routes.append(routes)
        # H is nonnegative, exactly q admissions and self.n placements.
        # A unit improvement dominates the entire range of all later terms.
        self.hs = 1+self.n*max_h
        self.ts = 1+self.n*max_t+q*(hi-lo)
        self.staged = False
        self.flow_fallback = False

    def lift(self, counts):
        selected = self.fixed.copy()
        for people, routes in zip(self.people, self.routes):
            start = 0
            for g, i in routes:
                stop = start+counts[i]
                for p in people[start:stop]:
                    selected[p] = g
                start = stop
        values = self.constant.copy()
        for count, arc in zip(counts, self.arcs):
            if count:
                for j in range(4):
                    values[j] += count*arc[3+j]
        return selected, tuple(values)

    def relaxed(self):
        if not self.n:
            return self.lift([])
        solver = min_cost_flow.SimpleMinCostFlow()
        for u, v, cap, r, d, h, t in self.arcs:
            cost = (((self.n+1)*d+r)*self.hs+h)*self.ts+t
            # Leave headroom for internal node potentials and total cost.
            if abs(cost)*max(len(self.supply)+1, 3*self.n) >= 1 << 58:
                self.flow_fallback = True
                return self.constrained(self.n)
            solver.add_arc_with_capacity_and_unit_cost(u, v, cap, cost)
        for i, supply in enumerate(self.supply):
            solver.set_node_supply(i, supply)
        status = solver.solve()
        if status == solver.BAD_COST_RANGE:
            self.flow_fallback = True
            return self.constrained(self.n)
        if status != solver.OPTIMAL:
            raise RuntimeError(f"Tie flow unresolved: {status}")
        return self.lift([solver.flow(i) for i in range(len(self.arcs))])

    def constrained(self, max_moves, upper=None):
        model = cp_model.CpModel()
        net = [[] for _ in self.supply]
        terms = [[], [], [], []]
        bounds = [0]*4
        x = []
        for u, v, cap, *costs in self.arcs:
            var = model.new_int_var(0, cap, "")
            net[u].append(var)
            net[v].append(-var)
            x.append(var)
            for j, cost in enumerate(costs):
                if cost:
                    terms[j].append(var*cost)
                    bounds[j] += cap*abs(cost)
        for edges, supply in zip(net, self.supply):
            model.add(sum(edges) == supply)
        r, d, h, t = map(sum, terms)
        model.add(r <= max_moves)
        if upper is None:
            primary = (self.n+1)*d+r
        else:
            model.add(d <= upper)
            primary = (self.n+1)*r+d
        # Large products can exceed exact double or int64 representation.
        # Pin proved integer optima stage by stage in that case.
        base = (self.n+2)*max(bounds[:2])
        if ((base*self.hs+bounds[2])*self.ts+bounds[3]) < 1 << 51:
            stages = [(primary*self.hs+h)*self.ts+t]
        else:
            if max(base, *bounds) >= 1 << 51:
                raise OverflowError("Tie inputs exceed the supported integer objective range")
            stages = [primary, h, t]
            self.staged = True
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = 0
        solver.parameters.linearization_level = 2
        solver.parameters.max_time_in_seconds = 10
        for j, expr in enumerate(stages):
            model.minimize(expr)
            status = solver.solve(model)
            if status != cp_model.OPTIMAL:
                raise RuntimeError(f"Tie integer solve unresolved: {solver.status_name(status)}")
            if j+1 < len(stages):
                model.add(expr == solver.value(expr))
        return self.lift([solver.value(v) for v in x])


class TiePressurePolicy(PressureGuardedPolicy):
    """One instance per trajectory. Optional row move_count overrides history."""

    def __init__(self, config, pressure, mode, tie_rule):
        super().__init__(config, {g: _nat(v) for g, v in pressure.items()}, mode)
        if tie_rule not in TIE_RULES:
            raise ValueError("Unknown tie rule")
        self.tie_rule = tie_rule
        self.move_counts = Counter()

    def _records(self, rows, zones, previous, required, eligible):
        name = self.tie_rule
        weight = 10 if name in ("lookahead", "correction") else int(name in ("repeat", "short_repeat"))
        for row in rows:
            p = row["pid"]
            if p not in previous and p not in eligible:
                continue
            old = zones[previous[p]] if p in previous else None
            status = 0 if old is not None else 1 if p in required else 2
            duration = max(1, _nat(row["remaining_est_steps"]))
            los = _nat(row.get("tie_los_steps", duration))
            horizon = _nat(row.get("horizon_cost", los))
            repeat = weight*int(old is not None and _nat(row.get("move_count", self.move_counts[p])) > 0)
            risk = horizon*_nat(row.get("correction_risk", 1)) if name == "correction" else 0
            future = horizon if name == "lookahead" else 0
            age = _nat(row.get("wait_steps", 0)) if status == 2 else 0
            admission = 0
            if status == 2:
                if name in ("overflow", "overflow_release"):
                    risk = _nat(row.get("overflow_cost", 0))
                    if name == "overflow_release":
                        risk += _nat(row.get("release_cost", 0))
                elif name not in ("fifo", "repeat"):
                    admission += los
                if name in ("fifo", "short_fifo"):
                    admission -= age
            key = (status, old, row["zone"], duration if self.config.forecast_tie else 0,
                   repeat, risk, future)
            yield p, key, admission, age

    def solve(self, rows, zones, previous, max_moves):
        _check_input(rows, zones, previous, max_moves)
        k, required, eligible, best = priority_cutoff(rows, zones, previous)
        d0 = locked_min_mismatch(rows, zones, previous, k, required, eligible)
        n = min(len(rows), len(zones))
        old = set(previous)
        free = (locked_min_mismatch(rows, zones, {}, n, required | old, eligible | old)
                if max_moves and old and d0 else d0)
        occupied = self.total_occupied+n
        limit = self.config.regret_bp*occupied//10000
        gate = len(rows) > len(zones) if self.mode == "pressure_queue" else 10*n >= 9*len(zones)
        allowance = 0 if gate else min(limit-self.total_regret, (self.config.instant_cap_bp*n+9999)//10000)
        if allowance < 0:
            raise ValueError("Past cumulative regret exceeds available credit")
        records = list(self._records(rows, zones, previous, required, eligible))
        path = []
        dstar = d0
        if free < d0:
            network = _Transport(records, zones, n, k-len(required), self.pressure, False)
            selected, value = network.relaxed()
            path.append("flow_cp" if network.flow_fallback else "flow")
            if value[1] != free:
                raise AssertionError("Relaxed tie network violates the matching bound")
            if value[0] > max_moves:
                selected, value = network.constrained(max_moves)
                path.append("bounded")
            dstar = value[1]
        upper = min(d0, dstar+allowance)
        if upper == d0:
            network = _Transport(records, zones, n, k-len(required), self.pressure, True)
            selected, value = network.relaxed()
            path.append("locked_cp" if network.flow_fallback else "locked")
        elif upper > dstar and value[0] > 1:
            # Otherwise D is fixed at D*, or R=1 is minimal since D0>upper.
            selected, value = network.constrained(max_moves, upper)
            path.append("guarded")
        assignment = _assign_beds(selected, zones, previous)
        f = evaluate(rows, zones, assignment, previous)
        validate(rows, zones, dict(assignment=assignment, f=f,
                                   waiting=sorted({r["pid"] for r in rows}-set(assignment))),
                 previous, max_moves)
        h = t = 0
        for p, key, admission, age in records:
            if p not in assignment:
                continue
            status, old_zone, pref, dur, repeat, risk, future = key
            g = zones[assignment[p]]
            t += admission + repeat*int(p in previous and assignment[p] != previous[p])
            if pref != g:
                h += dur*(100+self.pressure.get(g, 0))
                t += risk + future*(1+self.pressure.get(g, 0)//100)
        if (f[1] != best or not 0 <= dstar <= f[4] <= upper <= d0
                or (f[5], f[4], h, t) != value):
            raise AssertionError("Tie solution and actual-bed reconstruction disagree")
        regret = f[4]-dstar
        if self.total_regret+regret > limit:
            raise AssertionError("Cumulative matching budget violated")
        self.total_occupied = occupied
        self.total_regret += regret
        self.move_counts = Counter({r["pid"]: r.get("move_count", self.move_counts[r["pid"]]) +
                                    int(r["pid"] in previous and previous[r["pid"]] != assignment[r["pid"]])
                                    for r in rows if r["pid"] in assignment})
        self.last_audit = dict(priority_optimum=best, locked_mismatch=d0, minimum_mismatch=dstar,
                               mismatch_upper=upper, allowance=allowance, regret=regret,
                               cumulative_regret=self.total_regret, cumulative_occupied=occupied,
                               cumulative_limit=limit, forecast_cost=h, pressure_protected=gate)
        self.last_stats = dict(path="+".join(path), fixed=len(network.fixed),
                               groups=len(network.people), arcs=len(network.arcs), tie_cost=t,
                               tie_rule=self.tie_rule, staged=network.staged)
        return assignment

    __call__ = solve
