"""Independent exhaustive bed-level checks for the fixed-roster solver."""
from collections import Counter
from itertools import permutations
from random import Random
import unittest

from churn_roster_solver import fixed_exposure, solve_fixed_roster


class FixedRosterTests(unittest.TestCase):
    def test_brute_force(self):
        rng = Random(631)
        counts = Counter()
        knots = list(range(27))
        for index in range(350):
            n = rng.randint(1, 6)
            wards = rng.randint(1, min(3, n))
            zones = {b: "ABC"[b % wards] for b in range(n)}
            pressure = {g: rng.randint(20, 300) for g in zones.values()}
            k = rng.randint(0, n)
            arrivals = rng.randint(k, n + 1)
            prev = {p: p for p in range(k)}
            roster = set(range(min(n, arrivals)))
            admitted = {p: rng.randint(0, 9) for p in prev}
            moves = {p: rng.randint(0, 6) for p in prev}
            pref = {p: rng.choice(list(zones.values())) for p in range(arrivals)}
            rows, risk, severe = [], {}, set()
            for p in range(arrivals):
                score, initial = rng.randint(0, 5), rng.randint(0, 5)
                if max(score, initial) >= 4:
                    severe.add(p)
                length = rng.randint(11, 26)
                rows.append(dict(pid=p, zone=pref[p], score=score, initial_score=initial,
                                 W=1000 + 100 * score,
                                 clinical_cdf=[min(1, h / length) for h in knots]))
                # Uniform service time on 1..length, conditioned by hand.
                residual = length - (9 - admitted[p] if p in prev else 0)
                risk[p] = round(100 * sum(max(0, residual - h) / residual for h in range(12)))
            locked = {p: b for p, b in prev.items() if zones[b] == pref[p]}
            free = sorted(zones.keys() - set(locked.values()))
            other = sorted(roster - locked.keys())
            default = {**locked, **dict(zip(other, rng.sample(free, len(other))))}
            M = rng.randint(sum(default[p] != b for p, b in prev.items()), k)
            protected = {p for p, b in default.items() if p in severe and zones[b] == pref[p]}
            possibilities = []
            faces = {}
            for order in permutations(free, len(other)):
                plan = {**locked, **dict(zip(other, order))}
                moved = {p for p in prev if plan[p] != prev[p]}
                missed = {p for p in roster if zones[plan[p]] != pref[p]}
                if len(moved) > M or missed & protected:
                    continue
                burden = sum(risk[p] * (100 + pressure[zones[plan[p]]]) for p in missed)
                disruption = sum(10000 * (min(3, moves[p]) + int(9 - admitted[p] <= 3))
                                 for p in moved)
                possibilities.append((len(moved), len(missed), burden + disruption))
                # The grouped formulation preserves the original physical bed
                # whenever a patient remains in their original ward.
                if all(zones[plan[p]] != zones[prev[p]] for p in moved):
                    face=(len(moved),len(missed));cost=burden+disruption
                    faces[face]=min(faces.get(face,cost),cost)
            for upper in range(len(roster) + 1):
                for tie in (True, False):
                    valid = [(r, d, h if tie else 0) for r, d, h in possibilities if d <= upper]
                    args = (rows, zones, prev, default, M, upper, pressure, knots, admitted, 9, moves)
                    with self.subTest(instance=index, upper=upper, tie=tie):
                        if not valid:
                            with self.assertRaises(ValueError):
                                solve_fixed_roster(*args, risk_tie=tie)
                            counts["infeasible"] += 1
                            continue
                        out = solve_fixed_roster(*args, risk_tie=tie)
                        self.assertEqual((out["R"], out["D"], out["exposure"]), min(valid))
                        plan = out["assignment"]
                        self.assertEqual(plan.keys(), roster)
                        self.assertTrue(all(plan[p] == b for p, b in locked.items()))
                        self.assertTrue(all(zones[plan[p]] == pref[p] for p in protected))
                        if tie:
                            self.assertEqual(out["exposure"], fixed_exposure(
                                rows, zones, prev, plan, pressure, knots, admitted, 9, moves))
                        counts[out["solver"]] += 1
            for face,cost in faces.items():
                out=solve_fixed_roster(rows,zones,prev,default,M,face[1],pressure,knots,admitted,9,moves,exact_cost=face)
                self.assertEqual((out["R"],out["D"],out["exposure"]),(*face,cost))
        self.assertEqual(set(counts), {"infeasible", "fixed", "flow_rd", "flow_dr", "bounded"})


if __name__ == "__main__":
    unittest.main()
