"""Small physical-bed enumeration for the balanced near-roster optimizer."""
from itertools import combinations, permutations
from math import prod
from random import Random
import unittest

from balanced_roster_solver import balanced_values, solve_balanced


def row(p, z, score=2, initial=1, price=0, release=.25, wait=0):
    return dict(pid=p, zone=z, score=score, initial_score=initial, W=1000+100*score,
                clinical_cdf=[0.]*6 + [release]*6 + [1.], waiting_cost=price, wait_steps=wait)


def cases():
    rng = Random(43343)
    for _ in range(180):
        n = rng.randint(2, 5)
        zones = {j: "ABC"[j % 3] for j in range(n)}
        prev = {j: j for j in range(rng.randint(0, n))}
        N = rng.randint(max(len(prev), n-1), n+3)
        rows = [row(p, rng.choice("ABC"), rng.choice([1, 2, 2, 3, 4, 5]),
                    rng.choice([1, 2, 3, 3, 4]), rng.randint(-5, 9), rng.randrange(5)/4,
                    rng.randint(0, 9)) for p in range(N)]
        pressure = {g: rng.randint(0, 100) for g in "ABC"}
        moves = {p: rng.randint(0, 4) for p in prev}
        pending = set(range(N)) - prev.keys()
        k = min(n, N) - len(prev)
        strict = sorted(pending, key=lambda p: -rows[p]["score"])[:k]
        high = {p for p in range(N) if rows[p]["score"] >= 4}
        union = high | {p for p in range(N) if rows[p]["initial_score"] >= 4}
        severe = set(strict) & union
        ordinary = pending - union
        cutoff = min((rows[p]["score"] for p in set(strict)-severe), default=None)
        plans = []
        for extra in combinations(sorted(ordinary), k-len(severe)):
            new = set(extra) | severe
            floor = min((rows[p]["score"] for p in new), default=13)
            if any(rows[p]["score"] > floor and rows[p]["wait_steps"] >= 6 for p in ordinary-new):
                continue
            if any(rows[p]["score"] < cutoff-1 for p in extra):
                continue
            price = sum(rows[p]["waiting_cost"] for p in new)
            score = sum(rows[p]["score"] for p in new)
            roster = sorted(new | set(prev))
            for beds in permutations(zones, len(roster)):
                plan = dict(zip(roster, beds))
                changed = {p for p, b in prev.items() if plan[p] != b}
                if any(zones[prev[p]] in (rows[p]["zone"], zones[plan[p]]) for p in changed):
                    continue
                matched = {p for p in plan if rows[p]["zone"] == zones[plan[p]]}
                h = sum((1200 - 600 * rows[p]["clinical_cdf"][6]) * (100 + pressure[zones[plan[p]]])
                        for p in plan.keys()-matched)
                h += sum(10000 * (min(3, moves[p])+1) for p in changed)
                plans.append((plan, changed, matched, price, score, int(h)))
        max_score = sum(rows[p]["score"] for p in strict)
        clinical = rng.choice([q for q in plans if q[4] >= max_score-1])
        risk = rng.choice([q for q in plans if q[0].keys() == clinical[0].keys()
                           and (clinical[2] & union) <= q[2]])
        yield rows, zones, prev, pressure, moves, plans, clinical, risk, high, union, cutoff


def enumerate_plans(rows, zones, prev, plans, clinical, risk, high, union, epsilon, mode, lower, extra, threshold):
    base, moved, matched, price, score, _ = risk
    groups = [high, union, set(range(len(rows)))-high, set(range(len(rows)))-union]
    bonus = {}
    for p, r in enumerate(rows):
        g = r["zone"]
        occupied = [q for q, b in base.items() if zones[b] == g]
        if len(occupied) < list(zones.values()).count(g):
            vacancy = 1.
        else:
            vacancy = 1. - prod(1.-rows[q]["clinical_cdf"][6] for q in occupied if q != p)
        bonus[p] = round(100000 * vacancy * (1.-r["clinical_cdf"][6])) + 100000 * (p in high-prev.keys())
    candidates = {}
    for plan, changed, hit, cost, total, exposure in plans:
        if total < score or cost > price + epsilon or (clinical[2] & union)-hit:
            continue
        if any(len(changed & g) > len(moved & g) or len(hit & g) + tolerance < len(matched & g)
               for g, tolerance in zip(groups, [0, 0, lower, lower])):
            continue
        if len(matched) > len(hit):
            if (len(matched)-len(hit) > extra or len(changed) >= len(moved)
                    or any(rows[p]["clinical_cdf"][6] < threshold for p in moved-changed)):
                continue
        objective = (len(changed), len(plan)-len(hit), -len(hit & high), -len(hit & union),
                     exposure + (sum(bonus[p] for p in plan.keys()-hit) if mode == "future" else 0),
                     cost, -total)
        candidates[tuple(sorted(plan.items()))] = objective
    return candidates


class TestBalanced(unittest.TestCase):
    def test_enumeration(self):
        improved = exchanged = 0
        for rows, zones, prev, pressure, moves, plans, clinical, risk, high, union, cutoff in cases():
            tail = (pressure, list(range(13)), {p: 0 for p in prev}, 0, moves)
            for eps, mode, low, extra, release in [(0, "risk", 0, 0, 0.), (4, "risk", 0, 0, 0.),
                                                   (7, "future", 0, 0, 0.), (8, "future", 1, 0, .5),
                                                   (10, "risk", 1, 1, 0.), (12, "future", 1, 1, .5)]:
                valid = enumerate_plans(rows, zones, prev, plans, clinical, risk, high, union,
                                        eps, mode, low, extra, release)
                best = min(valid.values())
                answer = solve_balanced(rows, zones, prev, clinical[0], risk[0], len(prev), *tail,
                                        epsilon=eps, cost_mode=mode, cutoff=cutoff, lower_match_slack=low,
                                        mismatch_slack=extra, release_min=release)
                self.assertEqual(answer["status"], "OPTIMAL")
                self.assertEqual(answer["objective"], best)
                self.assertEqual(valid[tuple(sorted(answer["assignment"].items()))], best)
                self.assertEqual(answer["anchor"]["objective"], valid[tuple(sorted(risk[0].items()))])
                self.assertEqual(answer["anchor"]["exposure"], risk[5])
                values = balanced_values(rows, zones, prev, answer["assignment"], risk[0], *tail,
                                         cost_mode=mode)
                self.assertEqual(values, {k: answer[k] for k in values})
                if best == answer["anchor"]["objective"]:
                    self.assertEqual(answer["assignment"], risk[0])
                improved += best < answer["anchor"]["objective"]
                exchanged += answer["assignment"].keys() != risk[0].keys()
        self.assertGreater(improved, 20)
        self.assertGreater(exchanged, 10)

    def test_conditional_deferral(self):
        rows = [row(0, "B", release=.25), row(1, "B")]
        # Moving 0 to B and putting 1 in A would still give one match, so
        # make the new patient's preferred ward absent for this example.
        rows[1]["zone"] = "C"
        risk = {0: 1, 1: 0}
        args = (rows, {0: "A", 1: "B"}, {0: 0}, risk, risk, 1, {}, list(range(13)), {0: 0}, 0, {})
        for lower, mismatch, release, expected in [(1, 1, .25, 0), (1, 1, .26, 1),
                                                    (0, 1, 0., 1), (1, 0, 0., 1)]:
            out = solve_balanced(*args, epsilon=0, cost_mode="future", lower_match_slack=lower,
                                 mismatch_slack=mismatch, release_min=release)
            self.assertEqual(out["R"], expected)
            self.assertEqual(out["D"], 2-expected)

    def test_price_and_aged_exclusion(self):
        rows = [row(0, "C", score=3, price=-2), row(1, "C", score=2),
                row(2, "A", score=2, price=3), row(3, "B", score=3)]
        base = {0: 0, 1: 1}
        args = (rows, {0: "A", 1: "B"}, {}, base, base, 0, {}, list(range(13)), {}, 0, {})
        def run(eps):
            return solve_balanced(*args, epsilon=eps, cost_mode="risk", cutoff=3)
        self.assertEqual(run(5)["D"], 0)
        self.assertEqual(run(4)["D"], 1)
        rows[0]["wait_steps"] = 6
        self.assertEqual(run(5)["D"], 1)
        for kwargs in [dict(epsilon=-1, cost_mode="risk"), dict(epsilon=0, cost_mode="bad"),
                       dict(epsilon=0, cost_mode="future", release_min=1.1)]:
            with self.assertRaises(ValueError):
                solve_balanced(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()
