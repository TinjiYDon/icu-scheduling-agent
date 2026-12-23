"""Small independent bed enumerations and scalable state checks."""
import random
import unittest

from multistage_frontier import generate_candidates
from multistage_microcase import cases, enumerate_frontier, observations
from pressure_exact_test import row


class FrontierTests(unittest.TestCase):
    def compare(self, case, rows, prev, occupied, loss):
        exact, ref, limits = enumerate_frontier(case, rows, prev, occupied, loss)
        zones, pressure = case["zones"], case["pressure"]
        args = (rows, zones, prev, case["M"], pressure, occupied, loss)
        actions, guard = generate_candidates(*args, seed=7)
        self.assertEqual({k: actions[0][k] for k in ref}, ref)
        self.assertEqual((guard["minimum_mismatch"], guard["locked_mismatch"], guard["allowance"]),
                         (limits["Dstar"], limits["Dlocked"], limits["allowance"]))
        self.assertEqual(guard["cumulative_limit"], (occupied + limits["n"]) // 100)
        self.assertEqual({(a["R"], a["D"]) for a in actions}, {(a["R"], a["D"]) for a in exact})
        self.assertEqual(len(actions), len({tuple(sorted(a["assignment"].items())) for a in actions}))
        for a in actions:
            self.assertIn({k: a[k] for k in ref}, exact)
            self.assertLessEqual(a["regret"] + loss, guard["cumulative_limit"])
            if len(rows) > len(zones):
                self.assertEqual(a["regret"], 0)
        self.assertEqual((actions, guard), generate_candidates(
            rows[::-1], dict(reversed(list(zones.items()))), *args[2:], seed=7))
        return actions

    def test_all_microcase_worlds(self):
        # Visit every reachable observation on the full small frontier, including
        # the decision after the signal and states not visited by the reference.
        for case in cases():
            def visit(t, previous, admitted, occupied, loss, worlds):
                if t == case["H"]:
                    return
                for rows, prev, group in observations(case, worlds, t, previous, admitted):
                    actions = self.compare(case, rows, prev, occupied, loss)
                    exact, _, _ = enumerate_frontier(case, rows, prev, occupied, loss)
                    self.assertEqual(len(actions), len(exact))
                    for a in exact:
                        plan = a["assignment"]
                        updated = {**admitted, **{p: t for p in plan if p not in prev}}
                        visit(t+1, plan, updated, occupied+len(plan), loss+a["regret"], group)

            visit(0, case["initial"], dict.fromkeys(case["initial"], 0),
                  case["occupied"], case["loss"], case["worlds"])

    def test_random_states(self):
        rng = random.Random(969)
        for i in range(300):
            zones = {b: rng.choice("ABC") for b in range(rng.randrange(6))}
            rows = [row(str(p), rng.choice("ABCD"), rng.randrange(3), rng.randrange(5))
                    for p in range(rng.randrange(8))]
            k = rng.randint(0, min(len(zones), len(rows)))
            prev = dict(zip(rng.sample([r["pid"] for r in rows], k), rng.sample(list(zones), k)))
            case = dict(zones=zones, M=rng.randint(0, 5), pressure=dict(A=120, B=0, C=25))
            occupied = rng.randint(0, 600)
            with self.subTest(i=i):
                self.compare(case, rows, prev, occupied, rng.randint(0, occupied//100))

    def test_jump_over_plateau(self):
        # A full reciprocal swap needs two moves. Spending just one unit of
        # regret leaves R unchanged, so no such candidate can be admitted.
        for n in (40, 80):
            zones = dict(enumerate("AB" * (n // 2)))
            prev = {str(i): i for i in zones}
            rows = [row(p, "BA"[i % 2], remaining=i%4+1) for p, i in prev.items()]
            actions, guard = generate_candidates(rows, zones, prev, 4, {}, 500, 3)
            self.assertEqual(guard["allowance"], n // 40)
            expected = {(4, 0)} if n == 40 else {(4, 0), (2, 2)}
            self.assertEqual({(a["R"], a["regret"]) for a in actions}, expected)
            self.assertGreater(len(actions), len(expected))

    def test_cutoff_and_budget_history(self):
        rows = [dict(row(p, "A"), lookahead_duration=t) for p, t in zip("abc", [4, 2, 1])]
        actions, guard = generate_candidates(rows, {1:"A"}, {}, 0, {}, 299, 0, variants=1)
        self.assertEqual([a["assignment"] for a in actions], [{"a":1}, {"c":1}])
        self.assertEqual(guard["allowance"], 0)
        with self.assertRaises(ValueError):
            generate_candidates(rows, {1:"A"}, {}, 0, {}, 99, 1)


if __name__ == "__main__":
    unittest.main()
