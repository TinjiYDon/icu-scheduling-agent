"""Regression checks for the two separate experiments in wan.py."""
import random
import unittest
from itertools import permutations

if __package__:
    from . import wan
else:
    import wan


def row(pid, score, zone):
    return dict(pid=pid, score=score, W=1000+100*score, zone=zone)


class TestWan(unittest.TestCase):
    def test_hand_calculation(self):
        example = wan._microcase()
        self.assertEqual(example["stage1"]["rosters"], [[10001, 20001], [1, 20003], [2, 20004]])
        self.assertEqual(example["stage2"]["rosters"],
                         [[10001, 20001], [1, 10001, 20003], [1, 2, 20004]])
        self.assertTrue(example["recovered_by_nsga2"])
        case = example["case"]
        with self.assertRaises(ValueError):
            wan._measure(case, {1: 2})
        with self.assertRaises(ValueError):
            wan._measure(case, {10001: 1, 2: 2})
        self.assertIsNone(wan._measure(case, {10001: 1})["f12"])

    def test_shared_case_and_control(self):
        small, large = (wan._synthetic(20261221, n) for n in (80, 100))
        self.assertEqual(small["emergency"], large["emergency"])
        self.assertEqual(small["current"], large["current"])
        self.assertTrue(small["elective"].items() <= large["elective"].items())
        first = wan._evolve_stage(small, random.Random(7), 24, 8)["front"][0]
        for group in ("current", "elective"):
            small[group] = {p:(*a[:3],0) for p,a in small[group].items()}
        control = wan._measure(small, first["plan"], first)
        self.assertTrue(control["guards_15_17"])
        self.assertEqual(control["f22"], 0)
        self.assertEqual(control["f21"], sum(first["daily"]))

    def test_three_pareto_vectors(self):
        # Enumerate physical beds directly, independently of zone decoding.
        rows = [row("old", 1, "B"), row("high", 12, "A"), row("low", 9, "B")]
        zones = {4:"A", 10:"B"}
        for budget in (0, 1):
            feasible = set()
            for a,b in permutations(rows, 2):
                moves = int(b["pid"] == "old")
                if "old" in {a["pid"], b["pid"]} and moves <= budget:
                    feasible.add((-a["W"]-b["W"], (a["zone"] != "A")+(b["zone"] != "B"), moves))
            pareto = [v for v in feasible if not any(
                u != v and all(a <= b for a,b in zip(u,v)) for u in feasible)]
            self.assertEqual(len(pareto), 2 + budget)
            for variant in ("standard", "wan"):
                result = wan.wan_front(rows, zones, {"old":4}, budget, seed=8, variant=variant,
                                       population=40, generations=12)
                front = [(-s["f"][1], s["f"][4], s["f"][5]) for s in result["front"]]
                self.assertEqual(front, sorted(pareto))
                self.assertEqual(result["selected"], result["front"][0])
                self.assertFalse(result["complete"])

    def test_random_snapshots(self):
        for seed in range(100):
            rng = random.Random(seed)
            n, b = rng.randrange(40), rng.randrange(30)
            rows = [row(str(i), rng.randrange(13), rng.choice("ABCD")) for i in range(n)]
            zones = {i:rng.choice("ABC") for i in range(b)}
            prev = {str(i):i for i in range(rng.randrange(min(b,n)+1))}
            budget = rng.randrange(5)
            for variant in ("standard","wan"):
                report = wan.wan_front(rows,zones,prev,budget,seed=seed,variant=variant,
                                       population=20,generations=10)
                self.assertEqual(report["evaluations"], 220)
                vectors = set()
                for point in report["front"]:
                    a = point["assignment"]
                    self.assertTrue(prev.keys() <= a.keys())
                    self.assertEqual(len(set(a.values())), min(n,b))
                    score = sum(r["W"] for r in rows if r["pid"] in a)
                    mismatch = sum(r["zone"] != zones[a[r["pid"]]] for r in rows if r["pid"] in a)
                    moves = sum(a[p] != bed for p,bed in prev.items())
                    self.assertLessEqual(moves, budget)
                    vector = (-score, mismatch, moves)
                    self.assertEqual(vector, (-point["f"][1], point["f"][4], point["f"][5]))
                    self.assertNotIn(vector, vectors)
                    vectors.add(vector)
                for x,y in permutations(vectors, 2):
                    self.assertTrue(any(a>b for a,b in zip(x,y)))

    def test_soft_budget(self):
        report = wan.wan_front([row("A", 1, "A")], {1:"A"}, {}, 0, time_limit=0)
        self.assertEqual(report["evaluations"], 1)
        self.assertTrue(report["over_budget"])
        self.assertEqual(report["selected"]["assignment"], {"A":1})


if __name__ == "__main__":
    unittest.main()
