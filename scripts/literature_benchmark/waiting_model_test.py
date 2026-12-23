"""Independent tiny physical-bed oracle for waiting_model."""
from itertools import combinations, permutations
from pathlib import Path
from random import Random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pressure_exact import PressureGuardedPolicy
from pressure_exact_test import row, objectives
from stability_model import GuardConfig
from waiting_model import WaitingPolicy


def patient(p, zone, score, cost, age=0, initial=None, remaining=1):
    return dict(row(p, zone, score, remaining), initial_score=score if initial is None else initial,
                waiting_cost=cost, wait_steps=age)


class WaitingTests(unittest.TestCase):
    def check(self, rows, zones, prev, m, cap, guard, mode="pressure_queue", forecast=True):
        cfg = GuardConfig(regret_bp=1100, instant_cap_bp=4000, forecast_tie=forecast)
        pressure = {"A": 440, "B": 230}
        policy = WaitingPolicy(cfg, pressure, mode, loss_limit=cap, age_guard_steps=guard, loss_budget_bp=None)
        base = PressureGuardedPolicy(cfg, pressure, mode)
        for p in (policy, base):
            p.total_regret = 1
            p.total_occupied = 20
        ref = base(rows, zones, prev, m)
        result = policy(rows, zones, prev, m)
        by_id = {r["pid"]: r for r in rows}
        pending = set(by_id)-set(prev)
        heavy = {p for p in pending if max(by_id[p]["score"], by_id[p]["initial_score"]) >= 4}
        light = pending-heavy
        chosen = set(ref)-set(prev)
        cutoff = min((by_id[p]["score"] for p in chosen & light), default=0)
        limit = min(cap, len(chosen & light)) if all(by_id[p]["score"] < 4 for p in pending-chosen) else 0
        best_w, max_r, max_d, _ = objectives(rows, zones, prev, ref, pressure, forecast)
        def cost(a):
            return sum(by_id[p]["waiting_cost"] for p in a if p in pending)
        candidates = []
        for subset in combinations(sorted(pending), len(chosen)):
            new = set(subset)
            if new & heavy != chosen & heavy:
                continue
            if any(by_id[p]["score"] < cutoff-1 for p in new & light):
                continue
            if guard is not None and any(by_id[p]["wait_steps"] >= guard and
                                         by_id[p]["score"] > by_id[j]["score"]
                                         for p in light-new for j in new):
                continue
            for beds in permutations(zones, len(ref)):
                a = dict(zip((*prev, *subset), beds))
                w, r, d, h = objectives(rows, zones, prev, a, pressure, forecast)
                if w >= best_w-100*limit and r <= max_r and d <= max_d:
                    candidates.append(((cost(a), (best_w-w)//100, r, d, h), a))
        opt = min(v for v, _ in candidates)
        if cost(ref) == opt[0]:
            self.assertEqual(result, ref)
        else:
            self.assertIn(result, [a for v, a in candidates if v == opt])
        w, r, d, h = objectives(rows, zones, prev, result, pressure, forecast)
        audit = policy.last_audit
        self.assertEqual((audit["waiting_cost"], audit["ref_waiting_cost"], audit["raw_loss_score"],
                          audit["moves"], audit["mismatch"], audit["forecast_cost"]),
                         (cost(result), cost(ref), (best_w-w)//100, r, d, h))
        self.assertEqual(audit["regret"], max(0, d-base.last_audit["minimum_mismatch"]))
        self.assertEqual((policy.total_regret, policy.total_occupied), (1+audit["regret"], 20+len(ref)))
        self.assertEqual(audit["severe_ref"], sorted(chosen & heavy))
        self.assertEqual(audit["severe_selected"], audit["severe_ref"])
        self.assertTrue(audit["age_guard_ok"])
        return result, audit

    def test_bed_enumeration(self):
        rng = Random(133)
        for trial in range(400):
            zones = dict(enumerate(rng.choices("ABC", k=rng.randrange(6))))
            rows = [patient(str(i), rng.choice("ABCD"), rng.randrange(6), rng.randrange(-10, 31),
                            rng.randrange(12), rng.randrange(6), rng.randrange(1, 12))
                    for i in range(rng.randrange(8))]
            rng.shuffle(rows)
            k = rng.randint(0, min(len(rows), len(zones)))
            prev = dict(zip([r["pid"] for r in rows[:k]], rng.sample(list(zones), k)))
            with self.subTest(trial=trial):
                self.check(rows, zones, prev, rng.randrange(5), rng.randrange(4),
                           rng.choice((0, 6, None)), rng.choice(("pressure_queue", "pressure_90")),
                           bool(trial%4))

    def test_age_and_improved_matching(self):
        rows = [patient("a", "B", 2, 100, 6), patient("b", "A", 1, 0)]
        a, stats = self.check(rows, {1: "A"}, {}, 0, 1, None)
        self.assertEqual(a, {"b": 1})
        self.assertEqual((stats["minimum_mismatch"], stats["mismatch"], stats["regret"]), (1, 0, 0))
        for guard in (0, 6):
            self.assertEqual(self.check(rows, {1: "A"}, {}, 0, 1, guard)[0], {"a": 1})
        self.assertEqual(self.check(rows, {1: "A"}, {}, 0, 0, None)[0], {"a": 1})

    def test_oversubscribed_ordinary_beds(self):
        rng = Random(115)
        for trial in range(1500):
            zones = dict(enumerate(rng.choices("AB", k=rng.randrange(1, 6))))
            rows = [patient(str(i), rng.choice("ABC"), rng.randrange(4), rng.randrange(-10, 31),
                            rng.randrange(12), rng.randrange(4), rng.randrange(1, 9))
                    for i in range(len(zones)+rng.randrange(1, 4))]
            rng.shuffle(rows)
            k = rng.randrange(len(zones))
            prev = dict(zip([r["pid"] for r in rows[:k]], rng.sample(list(zones), k)))
            with self.subTest(trial=trial):
                self.check(rows, zones, prev, rng.randrange(4), rng.randrange(4),
                           rng.choice((0, 6, None)), rng.choice(("pressure_queue", "pressure_90")),
                           bool(trial%3))

    def test_membership_and_budget(self):
        rows = [patient("a", "A", 4, 100), patient("b", "A", 3, 100, initial=5),
                patient("c", "A", 3, 95), patient("d", "A", 3, 90), patient("e", "A", 2, 3),
                patient("f", "A", 2, 1), patient("g", "A", 1, -100)]
        for cap in (0, 1, 2, 5):
            a, audit = self.check(rows, dict(enumerate("AAAA")), {}, 2, cap, 6)
            self.assertTrue({"a", "b"} <= set(a))
            self.assertNotIn("g", a)
            self.assertEqual(audit["raw_loss_score"], min(2, cap))

    def test_strict_lower_wait_cost_precedes_exposure(self):
        rows = [patient("a", "B", 2, 200), patient("b", "B", 2, 100, remaining=5)]
        a, audit = self.check(rows, {1: "A"}, {}, 0, 0, 6)
        self.assertEqual(a, {"b": 1})
        self.assertGreater(audit["forecast_cost"], audit["ref_forecast_cost"])

    def test_rate_cap_and_no_credit_for_better_matching(self):
        pol = WaitingPolicy(GuardConfig(regret_bp=100), {}, loss_limit=1)
        for tick in range(1, 22):
            rows = [patient("a", "B", 2, 9), patient("b", "A", 1, 0)]
            a = pol(rows, {1: "A"}, {}, 0)
            limit = tick*1500//10000
            self.assertEqual(a, {"b": 1} if tick in (7, 14, 20) else {"a": 1})
            self.assertEqual(pol.total_low_admitted, tick)
            self.assertEqual(pol.total_score_loss, limit)
            self.assertEqual(pol.last_audit["cumulative_loss_limit"], limit)
            self.assertEqual(pol.total_regret, 0)
        replay = WaitingPolicy(pol.config, {}, loss_limit=1)
        for attr in ("total_low_admitted", "total_score_loss", "total_occupied", "total_regret"):
            setattr(replay, attr, getattr(pol, attr))
        self.assertEqual(pol(rows, {1: "A"}, {}, 0), replay(rows, {1: "A"}, {}, 0))
        self.assertEqual(pol.last_audit, replay.last_audit)

    def test_large_tied_wait_list(self):
        zones = dict(enumerate("AB"*80))
        rows = [patient(str(i), "AB"[i%2], 2, 10**8*(1200-i)) for i in range(1200)]
        pol = WaitingPolicy(GuardConfig(), {})
        a = pol(rows, zones, {}, 16)
        self.assertEqual(set(a), {str(i) for i in range(1040, 1200)})
        self.assertEqual(pol.last_audit["mismatch"], 0)
        self.assertEqual(pol.last_stats["groups"], 2)

    def test_strict_retains_original_beds_on_cost_tie(self):
        rows = [patient(p, "A", 1, 5) for p in "abcd"]
        pol = WaitingPolicy(GuardConfig(), {})
        zones = {1: "A", 2: "B"}
        expected = PressureGuardedPolicy(GuardConfig(), {}, "pressure_queue")(rows, zones, {}, 0)
        self.assertEqual(pol(rows, zones, {}, 0), expected)

    def test_severe_queue_gate(self):
        rows = [patient("a", "A", 5, 9), patient("b", "A", 5, 1), patient("c", "A", 3, 0)]
        a, audit = self.check(rows, {1: "A"}, {}, 0, 2, 6)
        self.assertFalse(audit["all_current_severe_admitted"])
        self.assertEqual(audit["loss_cap"], 0)
        self.assertEqual(audit["severe_ref"], sorted(a))


if __name__ == "__main__":
    unittest.main()
