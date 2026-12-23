"""Bed-level exhaustive oracle for bounded ordinary admissions."""
from itertools import combinations, permutations
from random import Random
import unittest

from churn_admission_solver import solve_near_roster


class AdmissionTests(unittest.TestCase):
    def test_ordinary_subsets_and_beds(self):
        rng = Random(70013)
        flexible, changed = 0, 0
        for test in range(300):
            n = rng.randint(2, 5)
            zones = {b: "ABC"[b % 3] for b in range(n)}
            prev = {p: p for p in range(rng.randint(0, n - 1))}
            pending = set(range(len(prev), n + rng.randint(1, 3)))
            need = n - len(prev)
            rows = []
            for p in range(n + len(pending) - need):
                score = rng.randint(0, 4)
                rows.append(dict(pid=p, score=score, initial_score=rng.randint(0, 4),
                                 zone=rng.choice(list(zones.values())), W=1000 + 100 * score,
                                 wait_steps=rng.randint(0, 9), waiting_cost=rng.randint(-30, 30),
                                 clinical_cdf=[0., .5, 1.]))
            strict = set(sorted(pending, key=lambda p: -rows[p]["score"])[:need])
            high = {p for p, r in enumerate(rows) if max(r["initial_score"], r["score"]) >= 4}
            cutoff = min((rows[p]["score"] for p in strict - high), default=None)
            cap = rng.choice([0, 1]) if strict - high else 0
            epsilon = rng.choice([0, 25, 50])
            score = sum(rows[p]["score"] for p in strict)
            locked = {p: b for p, b in prev.items() if zones[b] == rows[p]["zone"]}
            free = sorted(zones.keys() - set(locked.values()))

            def rosters():
                for people in combinations(sorted(pending), need):
                    new = set(people)
                    if new & high != strict & high:
                        continue
                    if any(rows[p]["score"] < cutoff - 1 for p in new - high):
                        continue
                    lowest = min(rows[p]["score"] for p in new)
                    if any(rows[p]["wait_steps"] >= 6 and rows[p]["score"] > lowest
                           for p in pending - high - new):
                        continue
                    loss = score - sum(rows[p]["score"] for p in new)
                    if loss <= cap:
                        yield new, loss, sum(rows[p]["waiting_cost"] for p in new)

            choices = list(rosters())
            baseline, base_loss, base_cost = rng.choice(choices)
            flexible += int(base_loss > 0)
            roster = sorted((prev.keys() | baseline) - locked.keys())
            default = {**locked, **dict(zip(roster, rng.sample(free, len(free))))}

            def physical(plan):
                moved = sum(plan[p] != b for p, b in prev.items())
                missed = {p for p, b in plan.items() if rows[p]["zone"] != zones[b]}
                return moved, missed

            M, misses = physical(default)
            protected = (high & default.keys()) - misses
            candidates = []
            for new, loss, cost in choices:
                if cost > base_cost + epsilon:
                    continue
                people = sorted((prev.keys() | new) - locked.keys())
                for beds in permutations(free):
                    plan = {**locked, **dict(zip(people, beds))}
                    r, incorrect = physical(plan)
                    if r <= M and len(incorrect) <= len(misses) and not protected & incorrect:
                        candidates.append((r, len(incorrect), loss, cost))
            with self.subTest(instance=test):
                out = solve_near_roster(rows, zones, prev, default, n, len(misses), {},
                                        [0, 6, 12], {p: 0 for p in prev}, 4, {},
                                        epsilon=epsilon, loss_cap=cap, cutoff=cutoff)
                self.assertEqual(tuple(out[k] for k in ("R", "D", "loss", "waiting_cost")),
                                 min(candidates))
                self.assertEqual(out["status"], "OPTIMAL")
                changed += int(set(out["assignment"]) != set(default))
        self.assertGreater(flexible, 0)
        self.assertGreater(changed, 0)


if __name__ == "__main__":
    unittest.main()
