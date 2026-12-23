"""Assignment-preserving lower-bound certificates for StableTieChoice.

Strict priority forces exactly q admissions from the lowest admitted score.
Their total admission cost is bounded below by the q cheapest, even if
some are negative (FIFO). All other fourth-level charges are nonnegative.
Of k initially mismatched incumbents, at least k-R stay in the original
bed, so the cheapest max(0,k-R) original mismatch charges are unavoidable.
A matched incumbent cannot move in a minimum-R solution: use a vacancy
or swap with an entrant in its original zone, reducing R without increasing D.
Thus at least max(0,R-never_moved_mismatched) repeated movers pay a penalty.
These three bounds cover disjoint cost terms. Their sum is valid even if
no solution can attain all three minima simultaneously.

Equality certifies the default's fourth-level optimality. Otherwise solve
the identical fourth-level model on the same prior history and adopt its
exact beds only for a strict improvement, as in StableTieChoice.
"""
from collections import Counter

from pressure_exact import PressureGuardedPolicy
from pressure_tie import TiePressurePolicy, _nat
from tie_choice import StableTieChoice


def _certificate(rule, rows, zones, prev, default, pressure, history):
    # Recover the cutoff from the certified strict-priority assignment.
    # This avoids sorting the entire waiting list again.
    cutoff = min((r["W"] for r in rows if r["pid"] in default and r["pid"] not in prev),
                 default=None)
    pure = rule in ("short", "fifo", "short_fifo")
    overflow = rule in ("overflow", "overflow_release")
    horizon_rule = rule in ("correction", "lookahead")
    repeat_weight = 10 if horizon_rule else int(rule in ("repeat", "short_repeat"))
    admission = []
    old_costs = []
    q = cost = moves = never = 0
    for r in rows:
        p = r["pid"]
        old = p in prev
        if not old and (cutoff is None or r["W"] < cutoff):
            continue
        on_cutoff = not old and r["W"] == cutoff
        assigned = p in default
        if old and repeat_weight:
            if not history[p] and zones[prev[p]] != r["zone"]:
                never += 1
            if default[p] != prev[p]:
                moves += 1
                cost += repeat_weight*int(history[p] > 0)
        if overflow:
            if on_cutoff:
                c = _nat(r.get("overflow_cost", 0))
                if rule == "overflow_release":
                    c += _nat(r.get("release_cost", 0))
                if assigned and zones[default[p]] != r["zone"]:
                    cost += c
            continue
        if rule == "repeat" or (not on_cutoff and not horizon_rule):
            continue
        los = _nat(r.get("tie_los_steps", max(1, r["remaining_est_steps"])))
        if on_cutoff:
            c = 0 if rule == "fifo" else los
            if rule in ("fifo", "short_fifo"):
                c -= _nat(r.get("wait_steps", 0))
            admission.append(c)
            if assigned:
                cost += c
                q += 1
        if horizon_rule:
            c = _nat(r.get("horizon_cost", los))
            if rule == "correction":
                c *= _nat(r.get("correction_risk", 1))
            if old and zones[prev[p]] != r["zone"]:
                old_costs.append(c if rule == "correction" else c*(1+pressure.get(zones[prev[p]], 0)//100))
            if assigned and zones[default[p]] != r["zone"]:
                cost += c if rule == "correction" else c*(1+pressure.get(zones[default[p]], 0)//100)
    constant = pure and (q == 0 or q == len(admission) or len(set(admission)) <= 1)
    lower = sum(sorted(admission)[:q])
    retained = sum(sorted(old_costs)[:max(0, len(old_costs)-moves)])
    repeated = repeat_weight*max(0, moves-never)
    return cost, constant, (lower, retained, repeated)


class CertifiedTieChoice(StableTieChoice):
    """Same API and assignments. last_stats includes lower_bound and its terms."""

    def solve(self, rows, zones, previous, max_moves):
        base = PressureGuardedPolicy(self.config, self.pressure, self.mode)
        base.total_occupied, base.total_regret = self.total_occupied, self.total_regret
        selected = base(rows, zones, previous, max_moves)
        history = Counter({r["pid"]: _nat(r["move_count"] if "move_count" in r else self.move_counts[r["pid"]])
                           for r in rows})
        original, constant, terms = _certificate(self.tie_rule, rows, zones, previous, selected,
                                                 self.pressure, history)
        lower = sum(terms)
        cost = original
        path = "default_constant" if constant else "default_bound"
        tie_path = None
        if lower > cost or (constant and lower != cost):
            raise AssertionError("Invalid lower bound on the default fourth cost")
        if lower < original:
            opt = TiePressurePolicy(self.config, self.pressure, self.mode, self.tie_rule)
            opt.total_occupied, opt.total_regret = self.total_occupied, self.total_regret
            opt.move_counts = history.copy()
            candidate = opt(rows, zones, previous, max_moves)
            tie_path = opt.last_stats["path"]
            cost = opt.last_stats["tie_cost"]
            if (opt.last_audit != base.last_audit or
                    sum(selected[p] != b for p, b in previous.items()) !=
                    sum(candidate[p] != b for p, b in previous.items())):
                raise AssertionError("Higher objectives or cumulative guard changed")
            if not lower <= cost <= original:
                raise AssertionError("Inconsistent fourth-level optimum")
            if cost < original:
                path, selected = "improved", candidate
            else:
                path = "default_equal"
        self.move_counts = Counter({p: history[p]+int(p in previous and previous[p] != b)
                                    for p, b in selected.items()})
        self.total_occupied, self.total_regret = base.total_occupied, base.total_regret
        self.last_audit = base.last_audit
        self.last_stats = dict(path=path, tie_cost=cost, default_tie_cost=original,
                               default_path=base.last_stats["path"], tie_path=tie_path,
                               tie_rule=self.tie_rule, lower_bound=lower,
                               admission_bound=terms[0], retained_bound=terms[1], repeat_bound=terms[2])
        return selected

    __call__ = solve
