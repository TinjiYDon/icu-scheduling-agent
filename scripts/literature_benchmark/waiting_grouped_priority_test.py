"""Physical-bed enumeration of stratified admissions and exact-bed preservation."""
from collections import Counter
from itertools import combinations, permutations
from pathlib import Path
from random import Random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pressure_exact import PressureGuardedPolicy
from pressure_exact_test import objectives
from stability_model import GuardConfig
from waiting_grouped_priority import StratifiedWaitingPolicy
from waiting_model_test import patient


class StratumTests(unittest.TestCase):
    def oracle(self, rows, zones, old, limit, mode="pressure_queue", forecast=True):
        cfg = GuardConfig(regret_bp=1500, instant_cap_bp=5000, forecast_tie=forecast)
        pressure = {"A": 340, "B": 20}
        refpol = PressureGuardedPolicy(cfg, pressure, mode)
        policy = StratifiedWaitingPolicy(cfg, pressure, mode)
        for pol in (policy, refpol):
            pol.total_occupied, pol.total_regret = 14, 1
        ref = refpol(rows, zones, old, limit)
        a = policy(rows, zones, old, limit)
        by_id = {r["pid"]: r for r in rows}
        pending = set(by_id)-set(old)
        new = set(ref)-set(old)
        protected = {p for p in new if by_id[p]["wait_steps"] >= 2 and
                     max(by_id[p]["score"], by_id[p]["initial_score"]) >= 4}
        def groups(ids):
            return Counter((by_id[p]["score"], by_id[p]["initial_score"]>=4) for p in ids)
        def cost(assigned):
            return sum(by_id[p]["waiting_cost"] for p in assigned if p in pending)
        w0, r0, d0, _ = objectives(rows, zones, old, ref, pressure, forecast)
        feasible = []
        for subset in combinations(sorted(pending), len(new)):
            if groups(subset) != groups(new) or not protected <= set(subset):
                continue
            for beds in permutations(zones, len(ref)):
                alt = dict(zip((*old, *subset), beds))
                w, r, d, h = objectives(rows, zones, old, alt, pressure, forecast)
                if w == w0 and r <= r0 and d <= d0:
                    feasible.append(((cost(alt), r, d, h), alt))
        best = min(v for v, _ in feasible)
        if best[0] == cost(ref):
            self.assertEqual(a, ref)
        else:
            self.assertIn(a, [alt for v, alt in feasible if v == best])
        audit = policy.last_audit
        self.assertEqual(audit["protected_severe"], sorted(protected))
        self.assertEqual(audit["severe_members_changed"], len(set(audit["severe_selected"])-set(audit["severe_ref"])))
        self.assertEqual(audit["severe_strata_ref"], audit["severe_strata_selected"])
        self.assertEqual(audit["strata_ref"], audit["strata_selected"])
        self.assertEqual((audit["priority_served"], audit["raw_loss_score"], audit["waiting_cost"]),
                         (w0, 0, cost(a)))
        self.assertEqual(policy.total_regret, refpol.total_regret)
        return a, audit

    def test_random(self):
        rng = Random(5591)
        for i in range(600):
            zones = dict(enumerate(rng.choices("AB", k=rng.randrange(6))))
            rows = [patient(str(j), rng.choice("ABC"), rng.choice((3,4,4,5)), rng.randrange(-10, 30),
                            rng.randrange(4), rng.choice((1,5)), rng.randrange(1,5))
                    for j in range(rng.randrange(8))]
            old = dict(zip([r["pid"] for r in rows], rng.sample(list(zones), rng.randint(0,len(zones)))))
            self.oracle(rows, zones, old, rng.randrange(4), "pressure_queue" if i%2 else "pressure_90", bool(i%3))

    def test_protection(self):
        for score, initial in ((4, 2), (3, 5)):
            rows = [patient("a", "A", score, 10, 1, initial), patient("b", "A", score, 0, 0, initial)]
            a, audit = self.oracle(rows, {1:"A"}, {}, 1)
            self.assertEqual(a, {"b": 1})
            self.assertEqual(audit["severe_members_changed"], 1)
            rows[0]["wait_steps"] = 2
            self.assertEqual(self.oracle(rows, {1:"A"}, {}, 1)[0], {"a":1})
            rows[0]["wait_steps"] = 0
            rows[1]["initial_score"] = 2 if initial == 5 else 5
            self.assertEqual(self.oracle(rows, {1:"A"}, {}, 1)[0], {"a":1})

    def test_two_strata_simultaneously(self):
        rows = [patient(p, "A", 4, c, 0, init) for p,c,init in
                (("a",10,1), ("b",9,6), ("c",1,1), ("d",2,6))]
        a, audit = self.oracle(rows, {1:"A",2:"A"}, {}, 2)
        self.assertEqual(set(a), {"c","d"})
        self.assertEqual(audit["severe_members_changed"], 2)


if __name__ == "__main__":
    unittest.main()
