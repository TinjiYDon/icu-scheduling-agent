"""Preserve the grouped baseline's exact beds whenever its fourth cost is optimal.

Both candidates use independent copies of the same pre-decision state. Only
the selected assignment updates the outer policy. This is a binary preference
for the default, not an extra distance objective among strict improvements.
"""
from collections import Counter

from pressure_exact import PressureGuardedPolicy
from pressure_tie import TiePressurePolicy, _nat
from stability_model import priority_cutoff


_ADMISSION = ("short", "fifo", "short_fifo")


def _costs(rule, rows, zones, previous, pressure):
    """Compute T independently as a sum of admission, mismatch and move costs."""
    k, required, eligible, _ = priority_cutoff(rows, zones, previous)
    cutoff = eligible-required
    q = k-len(required)
    admission = {}
    mismatch = {}
    for r in rows:
        p = r["pid"]
        if p not in previous and p not in eligible:
            continue
        los = _nat(r.get("tie_los_steps", max(1, r["remaining_est_steps"])))
        if p in cutoff:
            age = _nat(r.get("wait_steps", 0))
            if rule in ("overflow", "overflow_release"):
                mismatch[p] = _nat(r.get("overflow_cost", 0))
                if rule == "overflow_release":
                    mismatch[p] += _nat(r.get("release_cost", 0))
            elif rule == "fifo":
                admission[p] = -age
            elif rule == "short_fifo":
                admission[p] = los-age
            elif rule != "repeat":
                admission[p] = los
        if rule in ("lookahead", "correction"):
            mismatch[p] = _nat(r.get("horizon_cost", los))
            if rule == "correction":
                mismatch[p] *= _nat(r.get("correction_risk", 1))

    # Exactly q cutoff members must enter. If all enter, none enter, or
    # each has the same cost, every original optimum has the same T.
    constant = rule in _ADMISSION and (q == 0 or q == len(cutoff) or len(set(admission.values())) <= 1)
    pref = {r["pid"]: r["zone"] for r in rows} if mismatch else {}
    weight = 10 if rule in ("lookahead", "correction") else int(rule in ("repeat", "short_repeat"))

    def score(assignment, history):
        result = sum(c for p, c in admission.items() if p in assignment)
        for p, c in mismatch.items():
            if p in assignment:
                g = zones[assignment[p]]
                if g != pref[p]:
                    result += c*(1+pressure.get(g, 0)//100) if rule == "lookahead" else c
        if weight:
            result += weight*sum(history[p] > 0 and assignment[p] != b for p, b in previous.items())
        return result

    return constant, score


class StableTieChoice(TiePressurePolicy):
    """Drop-in pressure policy. Supply move_count on rows for snapshot replay."""

    def solve(self, rows, zones, previous, max_moves):
        default = PressureGuardedPolicy(self.config, self.pressure, self.mode)
        default.total_occupied, default.total_regret = self.total_occupied, self.total_regret
        chosen = default(rows, zones, previous, max_moves)
        history = Counter({r["pid"]: _nat(r.get("move_count", self.move_counts[r["pid"]])) for r in rows})
        constant, score = _costs(self.tie_rule, rows, zones, previous, self.pressure)
        original = cost = score(chosen, history)
        path, tie_path = "default_constant", None
        if not constant:
            opt = TiePressurePolicy(self.config, self.pressure, self.mode, self.tie_rule)
            opt.total_occupied, opt.total_regret = self.total_occupied, self.total_regret
            opt.move_counts = history.copy()
            alternative = opt(rows, zones, previous, max_moves)
            tie_path = opt.last_stats["path"]
            cost = score(alternative, history)
            # D is D* + regret in the audit. R is checked separately.
            if (default.last_audit != opt.last_audit or
                    sum(chosen[p] != b for p, b in previous.items()) !=
                    sum(alternative[p] != b for p, b in previous.items())):
                raise AssertionError("Tie choice changed a higher objective or the guard")
            if cost != opt.last_stats["tie_cost"] or cost > original:
                raise AssertionError("Incorrect fourth cost or strict regression")
            if cost < original:
                path, chosen = "improved", alternative
            else:
                path = "default_equal"

        self.move_counts = Counter({p: history[p]+int(p in previous and previous[p] != b)
                                    for p, b in chosen.items()})
        self.total_occupied, self.total_regret = default.total_occupied, default.total_regret
        self.last_audit = default.last_audit
        self.last_stats = dict(path=path, tie_cost=cost, default_tie_cost=original,
                               default_path=default.last_stats["path"], tie_path=tie_path,
                               tie_rule=self.tie_rule)
        return chosen

    __call__ = solve
