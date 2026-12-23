"""Physical-bed checks for protected placement and conditional return deferral."""
import unittest

from balanced_proactive_solver import proactive_values, solve_proactive
from balanced_roster_solver_test import cases, row


def brute(rows, zones, prev, plans, risk, high, union, tariffs, eps, mode, lo, hi, d, threshold):
    base, moved, matched, price, score, _ = risk
    groups = [high, union, set(range(len(rows)))-high, set(range(len(rows)))-union]
    if mode == "placement":
        hi = d = 0
    candidates = {}
    for plan, changed, hit, cost, total, exposure in plans:
        if total < score or cost > price + eps:
            continue
        if any(len(changed & g) > len(moved & g) for g in groups):
            continue
        if any(len(hit & g) + lo < len(matched & g) for g in groups[2:]):
            continue
        deferred = (matched & union) - hit
        spared = (moved - changed) & high
        if len(deferred) > hi or not deferred <= spared or len(matched)-len(hit) > d:
            continue
        if deferred or len(matched) > len(hit):
            if (len(changed) >= len(moved) or len(changed & high) >= len(moved & high)
                    or any(rows[p]["clinical_cdf"][6] < threshold for p in spared)):
                continue
        premium = sum(round(1000 * tariffs[zones[plan[p]]] * (1.-rows[p]["clinical_cdf"][6]))
                      for p in (plan.keys() & union)-hit)
        objective = (len(changed), len(plan)-len(hit), -len(hit & high), -len(hit & union),
                     exposure+premium, cost, -total)
        candidates[tuple(sorted(plan.items()))] = objective
    return candidates


class TestProactive(unittest.TestCase):
    def test_enumeration(self):
        changed = deferred = 0
        for rows, zones, prev, pressure, moves, plans, clinical, risk, high, union, cutoff in cases():
            tail = (pressure, list(range(13)), {p: 0 for p in prev}, 0, moves)
            tariffs = {g: 200-2*pressure[g] for g in pressure}
            for eps, mode, lo, hi, d, release in [
                    (0, "placement", 0, 0, 0, 0.), (7, "placement", 0, 1, 1, .5),
                    (8, "deferral", 0, 1, 0, .25), (10, "deferral", 0, 1, 1, 0.),
                    (12, "deferral", 1, 0, 1, .5), (12, "deferral", 1, 1, 1, .5)]:
                valid = brute(rows, zones, prev, plans, risk, high, union, tariffs,
                              eps, mode, lo, hi, d, release)
                best = min(valid.values())
                answer = solve_proactive(rows, zones, prev, clinical[0], risk[0], len(prev), *tail,
                                         epsilon=eps, mode=mode, cutoff=cutoff, lower_match_slack=lo,
                                         high_match_slack=hi, mismatch_slack=d,
                                         release_min=release, high_dest_pressure=tariffs)
                self.assertEqual(answer["status"], "OPTIMAL")
                self.assertEqual(answer["objective"], best)
                self.assertEqual(valid[tuple(sorted(answer["assignment"].items()))], best)
                self.assertEqual(answer["anchor"]["objective"], valid[tuple(sorted(risk[0].items()))])
                values = proactive_values(rows, zones, prev, answer["assignment"], risk[0], *tail,
                                          high_dest_pressure=tariffs)
                self.assertEqual(values, {k: answer[k] for k in values})
                if best == answer["anchor"]["objective"]:
                    self.assertEqual(answer["assignment"], risk[0])
                changed += best < answer["anchor"]["objective"]
                deferred += answer["high_matches"] < answer["anchor"]["high_matches"]
        self.assertGreater(changed, 20)
        self.assertGreater(deferred, 0)

    def test_high_return(self):
        rows = [row(0, "B", score=4, release=.25), row(1, "C")]
        risk = {0: 1, 1: 0}
        args = (rows, {0: "A", 1: "B"}, {0: 0}, risk, risk, 1, {}, list(range(13)), {0: 0}, 0, {})
        for hi, mismatch, release, expected in [(1, 1, .25, 0), (1, 1, .26, 1),
                                                (0, 1, 0., 1), (1, 0, 0., 1)]:
            out = solve_proactive(*args, epsilon=0, mode="deferral", high_match_slack=hi,
                                  mismatch_slack=mismatch, release_min=release)
            self.assertEqual(out["R"], expected)
            self.assertEqual(out["D"], 2-expected)
        # A formerly high patient with a current score of three remains protected.
        rows[0].update(initial_score=5, score=3, W=1300)
        out = solve_proactive(*args, epsilon=0, mode="deferral", high_match_slack=1,
                              lower_match_slack=1, mismatch_slack=1)
        self.assertEqual(out["assignment"], risk)

    def test_dynamic_destination(self):
        rows = [row(0, "C", score=5), row(1, "C")]
        risk = {0: 0, 1: 1}
        args = (rows, {0: "A", 1: "B"}, {}, risk, risk, 0, {}, list(range(13)), {}, 0, {})
        output = solve_proactive(*args, epsilon=0, mode="placement", high_dest_pressure={"A": 200, "B": 10})
        self.assertEqual(output["assignment"], {0: 1, 1: 0})
        self.assertEqual((output["pressure_cost"], output["anchor"]["pressure_cost"]), (7500, 150000))
        self.assertEqual(solve_proactive(*args, epsilon=0, mode="placement")["assignment"], risk)
        for kwargs in [dict(epsilon=-1), dict(epsilon=0, mode="bad"), dict(epsilon=0, release_min=1.1),
                       dict(epsilon=0, high_dest_pressure={"A": -1})]:
            with self.assertRaises(ValueError):
                solve_proactive(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()
