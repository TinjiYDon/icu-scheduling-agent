"""Physical-bed and ordinary-roster enumeration independent of the CP model."""
from collections import Counter
from random import Random
import unittest
from unittest.mock import patch

from ortools.sat.python import cp_model

from balanced_roster_solver_test import cases, row
from first_placement_solver import first_values, solve_first


def random_projection(rows, zones, prev, rng):
    cap = dict(Counter(zones.values()))
    high = {g: [rng.randint(0, m) for m in (800, 2300, 5300)] for g in cap}
    return dict(horizons=[1, 3, 6], weights=[1, 2, 3], capacity=cap, arrival_high=high,
                arrival_total={g: [v+rng.randint(0, 3100) for v in a] for g, a in high.items()},
                survival={r["pid"]: sorted([rng.randrange(1001) for _ in range(3)], reverse=True)
                          for r in rows},
                queue_demand={r["pid"]: [rng.randrange(1001) for _ in range(3)]
                              for r in rows if r["pid"] not in prev})


def enumerate_beds(rows, zones, prev, plans, anchor, clinical, high, protected, q, mode, order, eps):
    ref, movers, matched, _, score, _ = anchor
    groups = (high, protected, set(range(len(rows)))-high, set(range(len(rows)))-protected)
    result = {}
    for plan, changed, hit, price, raw, exposure in plans:
        if raw < score or price > clinical[3]+eps or not changed <= movers:
            continue
        if mode == "fixed" and plan.keys() != ref.keys():
            continue
        if mode != "joint" and any(plan[p] != ref[p] for p in prev):
            continue
        if (protected & matched)-hit:
            continue
        if any(len(hit & g) < len(matched & g) or
               len((hit & g)-prev.keys()) < len((matched & g)-prev.keys()) for g in groups):
            continue
        first = hit-prev.keys()
        penalty = 0
        for j, w in enumerate(q["weights"]):
            for g, cap in q["capacity"].items():
                blocked = sum(q["survival"][p][j] for p, b in plan.items() if zones[b] == g)
                for group, factor in (("high", 3), ("total", 1)):
                    demand = q["arrival_"+group][g][j] + sum(
                        q["queue_demand"][p][j] for p in q["queue_demand"] if p not in plan
                        and rows[p]["zone"] == g and (group == "total" or p in high))
                    u = blocked+demand-1000*cap
                    penalty += w*factor*max(0, u, 2*u-1000, 3*u-3000, 4*u-7000)
        key = (-len(first & high), -len(first))
        obj = key+(penalty,) if order == "first" else (penalty,)+key
        result[tuple(sorted(plan.items()))] = obj+(len(changed), len(plan)-len(hit), exposure, price, -raw)
    return result


class TestFirstPlacement(unittest.TestCase):
    def test_enumeration(self):
        rng = Random(73219)
        improved = exchanged = diff = 0
        for rows, zones, prev, pressure, moves, plans, clinical, ref, high, union, cutoff in cases():
            q = random_projection(rows, zones, prev, rng)
            tail = (pressure, list(range(13)), {p: 0 for p in prev}, 0, moves)
            for mode in ("fixed", "near", "joint"):
                results = []
                for order in ("first", "forecast"):
                    valid = enumerate_beds(rows, zones, prev, plans, ref, clinical, high, union, q, mode, order, 9)
                    out = solve_first(rows, zones, prev, ref[0], clinical[0], len(prev), *tail,
                                      projection=q, mode=mode, cutoff=cutoff, epsilon=9, objective_mode=order)
                    self.assertEqual(out["status"], "OPTIMAL")
                    self.assertEqual(out["anchor"]["objective"], valid[tuple(sorted(ref[0].items()))])
                    best = min(valid.values())
                    self.assertEqual(out["objective"], best)
                    self.assertEqual(valid[tuple(sorted(out["assignment"].items()))], best)
                    v = first_values(rows, zones, prev, out["assignment"], ref[0], *tail,
                                     projection=q, objective_mode=order)
                    self.assertEqual(v, {k: out[k] for k in v})
                    if best == out["anchor"]["objective"]:
                        self.assertEqual(out["assignment"], ref[0])
                    improved += best < out["anchor"]["objective"]
                    exchanged += ref[0].keys() != out["assignment"].keys()
                    results.append(out["shortage"])
                diff += results[0] != results[1]
        self.assertGreater(improved, 30)
        self.assertGreater(exchanged, 0)
        self.assertGreater(diff, 0)

    def test_release_dependent_placement(self):
        # Both patients lack a bed of their preferred type. Place the likely
        # early release in the ward anticipating additional priority demand.
        rows = [row(0, "C", score=4), row(1, "C")]
        zones = {0: "A", 1: "B"}
        anchor = {0: 0, 1: 1}
        args = (rows, zones, {}, anchor, anchor, 0, {}, list(range(13)), {}, 0, {})
        q = dict(horizons=[3], weights=[1], capacity={"A": 1, "B": 1},
                 survival={0: [900], 1: [100]}, queue_demand={0: [0], 1: [0]},
                 arrival_high={"A": [900], "B": [0]}, arrival_total={"A": [900], "B": [0]})
        opts = dict(projection=q, mode="fixed", cutoff=2, epsilon=0)
        out = solve_first(*args, **opts)
        self.assertEqual(out["assignment"], {0: 1, 1: 0})
        self.assertEqual((out["anchor"]["shortage"], out["shortage"]), (3200, 0))
        q["survival"][0] = [100]
        self.assertEqual(solve_first(*args, **opts)["assignment"], anchor)
        for edit in (dict(mode="other"), dict(objective_mode="other"), dict(epsilon=-1),
                     dict(projection=dict(q, capacity={"A": 1})),
                     dict(projection=dict(q, survival={0: [1001], 1: [0]}))):
            with self.assertRaises(ValueError):
                solve_first(*args, **{**opts, **edit})

    def test_absolute_clinical_ceiling(self):
        rows = [row(0, "B", price=-4), row(1, "B", price=1), row(2, "A", price=3)]
        zones = {0: "A"}
        q = random_projection(rows, zones, {}, Random(9))
        args = (rows, zones, {}, {1: 0}, {0: 0}, 0, {}, list(range(13)), {}, 0, {})
        kwargs = dict(projection=q, mode="near", cutoff=2)
        with self.assertRaises(ValueError):
            solve_first(*args, **kwargs, epsilon=4)
        self.assertNotIn(2, solve_first(*args, **kwargs, epsilon=5)["assignment"])
        self.assertIn(2, solve_first(*args, **kwargs, epsilon=7)["assignment"])

    def test_recovery_or_reference(self):
        rows = [row(0, "C", score=4), row(1, "C")]
        zones = {0: "A", 1: "B"}
        anchor = {0: 0, 1: 1}
        args = (rows, zones, {}, anchor, anchor, 0, {}, list(range(13)), {}, 0, {})
        q = dict(horizons=[3], weights=[1], capacity={"A": 1, "B": 1},
                 survival={0: [900], 1: [100]}, queue_demand={0: [0], 1: [0]},
                 arrival_high={"A": [900], "B": [0]}, arrival_total={"A": [900], "B": [0]})
        original = cp_model.CpSolver.solve

        def simulate_interrupt(interrupts, order):
            calls = []

            def wrapped(solver, model):
                calls.append(None)
                forced = interrupts.get(len(calls)-1)
                if forced == cp_model.UNKNOWN:
                    return forced
                real = original(solver, model)
                return forced if forced is not None else real

            with patch.object(cp_model.CpSolver, "solve", wrapped):
                return solve_first(*args, projection=q, mode="fixed", cutoff=2, epsilon=0,
                                   objective_mode=order)

        for order in ("first", "forecast"):
            normal = simulate_interrupt({}, order)
            self.assertNotIn("recovery", normal)
            self.assertNotEqual(normal["assignment"], anchor)
            for stage in (0, 1):
                for forced in (cp_model.UNKNOWN, cp_model.FEASIBLE):
                    recovered = simulate_interrupt({stage: forced}, order)
                    log = recovered.pop("recovery")
                    self.assertEqual(recovered, normal)
                    self.assertEqual(log["failed_stage"], stage)
                    self.assertEqual(log["original_status"], forced.name)
                    self.assertEqual(len(log["stages"]), 3 if stage else 8)
                    self.assertTrue(all(s["status"] == "OPTIMAL" for s in log["stages"]))
                    rejected = simulate_interrupt({stage: forced, stage+2: forced}, order)
                    self.assertEqual(rejected["status"], "UNRESOLVED")
                    self.assertEqual(rejected["solver"], "first_reference")
                    self.assertEqual(rejected["assignment"], anchor)
                    self.assertEqual(rejected["recovery"]["stages"][-1]["status"], forced.name)
                    self.assertEqual(rejected["anchor"], {k: rejected[k] for k in rejected["anchor"]})
            for status in (cp_model.INFEASIBLE, cp_model.MODEL_INVALID):
                with self.assertRaises(AssertionError):
                    simulate_interrupt({1: status}, order)
                with self.assertRaises(AssertionError):
                    simulate_interrupt({0: cp_model.UNKNOWN, 1: status}, order)


if __name__ == "__main__":
    unittest.main()
