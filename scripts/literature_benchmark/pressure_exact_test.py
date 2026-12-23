"""Oracle tests for pressure_exact. Run directly or with pytest.

Optional: python pressure_exact_test.py --replay [--seeds 1] [--saved-only]
Reconstruct the frozen exploratory states, including their original budget
histories. Compare both policies on exactly the same input, without requiring
the same arbitrary tie resolution or feeding a new assignment into the replay.
"""
from __future__ import annotations

import argparse
from collections import Counter
from itertools import combinations, permutations
from pathlib import Path
import random
import sys
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pressure_exact import GuardedPolicy, PressureGuardedPolicy
from stability_model import GuardConfig
from pressure_model import PressureGuardedPolicy as ReferencePolicy


def objectives(rows, zones, prev, assignment, pressure, forecast):
    by_id = {r["pid"]: r for r in rows}
    assert len(assignment) == min(len(rows), len(zones))
    assert set(prev) <= assignment.keys() <= by_id.keys()
    assert len(set(assignment.values())) == len(assignment)
    assert all(b in zones for b in assignment.values())
    cost = mismatches = 0
    for p, bed in assignment.items():
        g = zones[bed]
        if by_id[p]["zone"] != g:
            mismatches += 1
            if forecast:
                cost += max(1, by_id[p]["remaining_est_steps"]) * (100 + pressure.get(g, 0))
    moves = sum(assignment[p] != b for p, b in prev.items())
    return sum(by_id[p]["W"] for p in assignment), moves, mismatches, cost


def oracle(rows, zones, prev, limit, policy):
    """Enumerate actual beds, including same-zone swaps and cutoff ties."""
    n = min(len(rows), len(zones))
    values = []
    cfg = policy.config
    for subset in combinations([r["pid"] for r in rows if r["pid"] not in prev], n-len(prev)):
        for beds in permutations(zones, n):
            assignment = dict(zip((*prev, *subset), beds))
            v = objectives(rows, zones, prev, assignment, policy.pressure, cfg.forecast_tie)
            if v[1] <= limit:
                values.append(v)
    best = max(v[0] for v in values)
    values = [v for v in values if v[0] == best]
    d0 = min(v[2] for v in values if not v[1])
    dstar = min(v[2] for v in values)
    occupied = policy.total_occupied + n
    credit = cfg.regret_bp * occupied // 10000
    allowance = cfg.static_allowance
    if allowance is None:
        allowance = min(credit-policy.total_regret, (cfg.instant_cap_bp*n+9999)//10000)
    gate = {}
    if isinstance(policy, PressureGuardedPolicy):
        protected = (len(rows) > len(zones) if policy.mode == "pressure_queue"
                     else 10*n >= 9*len(zones))
        gate["pressure_protected"] = protected
        if protected:
            allowance = 0
    upper = min(d0, dstar+allowance)
    target = min(v for v in values if v[2] <= upper)
    regret = target[2]-dstar
    audit = dict(priority_optimum=best, locked_mismatch=d0, minimum_mismatch=dstar,
                 mismatch_upper=upper, allowance=allowance, regret=regret,
                 cumulative_regret=policy.total_regret+regret, cumulative_occupied=occupied,
                 cumulative_limit=credit, forecast_cost=target[-1], **gate)
    return target, audit


def row(p, zone, score=0, remaining=1):
    return dict(pid=p, zone=zone, score=score, W=1000+100*score, remaining_est_steps=remaining)


class ExactTests(unittest.TestCase):
    def check(self, rows, zones, prev, limit, policy):
        target, audit = oracle(rows, zones, prev, limit, policy)
        ans = policy(rows, zones, prev, limit)
        self.assertEqual(objectives(rows, zones, prev, ans, policy.pressure,
                                    policy.config.forecast_tie), target)
        self.assertEqual(policy.last_audit, audit)
        return ans

    def test_exhaustive_beds(self):
        rng = random.Random(317)
        pressure = {"A": 0, "B": 175, "C": 500}
        config = GuardConfig(regret_bp=2400, instant_cap_bp=4000)
        policies = [GuardedPolicy(config, pressure),
                    GuardedPolicy(GuardConfig(static_allowance=1), pressure),
                    GuardedPolicy(GuardConfig(forecast_tie=False), pressure),
                    PressureGuardedPolicy(config, pressure, "pressure_90"),
                    PressureGuardedPolicy(config, pressure, "pressure_queue")]
        for trial in range(500):
            zones = {i: rng.choice("ABC") for i in range(rng.randrange(6))}
            rows = [row(str(i), rng.choice("ABCD"), rng.randrange(3), rng.randrange(8))
                    for i in range(rng.randrange(8))]
            rng.shuffle(rows)
            k = rng.randint(0, min(len(rows), len(zones)))
            prev = dict(zip([r["pid"] for r in rows[:k]], rng.sample(list(zones), k)))
            limit = rng.choice((0, 1, 2, 3, 8, 20))
            with self.subTest(trial=trial):
                self.check(rows, zones, prev, limit, rng.choice(policies))

    def test_restricted_cycle_and_partial_improvement(self):
        rows = [row(p, z) for p, z in zip("abcd", "BADC")]
        prev = dict(zip("abcd", range(4)))
        zones = dict(enumerate("ABCD"))
        for m in (1, 2, 3, 4, 10):
            for slack in (0, 1, 2, 3):
                self.check(rows, zones, prev, m,
                           GuardedPolicy(GuardConfig(static_allowance=slack), {}))

    def test_group_lifting_and_determinism(self):
        rows = [row("a", "A", 1), row("b", "A", 2), row("c", "A", 3),
                row("d", "A", 4), row("e", "A", 0, 5), row("f", "A", 0, 2)]
        zones = dict(enumerate("BAACB"))
        prev = {"a": 1, "b": 2}
        def solve(rs, zs):
            return self.check(rs, zs, prev, 8, GuardedPolicy(GuardConfig(), {"B": 300}))
        answer = solve(rows, zones)
        self.assertEqual(answer, solve(rows[::-1], dict(reversed(list(zones.items())))))
        self.assertEqual((answer["a"], answer["b"]), (1, 2))
        self.assertIn("f", answer)
        self.assertNotIn("e", answer)

    def test_large_binding_move_budget(self):
        """Full, two-zone synthetic swap. Every newcomer to A must replace
        someone leaving A, so each direction uses exactly M/2 moves at D*.
        Exchange the longest predicted stays within each old zone first.
        """
        for n in (120, 160):
            m = n // 10
            zones = dict(enumerate("AB" * (n//2)))
            rows = [row(str(i), "B" if i%2 == 0 else "A", i%13, 1+(i//2)%9)
                    for i in range(n)]
            prev = {str(i): i for i in range(n)}
            pressure = {"A": 50, "B": 300}
            policy = PressureGuardedPolicy(GuardConfig(regret_bp=100), pressure, "pressure_90")
            assignment = policy(rows, zones, prev, m)
            remaining = sorted(1+i%9 for i in range(n//2))[:-m//2]
            self.assertEqual(objectives(rows, zones, prev, assignment, pressure, True),
                             (sum(r["W"] for r in rows), m, n-m, 550*sum(remaining)))
            self.assertEqual(policy.last_audit["minimum_mismatch"], n-m)
            self.assertEqual(policy.last_audit["locked_mismatch"], n)
            self.assertEqual(policy.last_stats["path"], "flow+bounded")


def replay(seeds=None, saved_only=False):
    from evaluation import state_rows
    from run_stability_benchmark import CONFIGS, OUT, group, load, pressure_for

    design = load(OUT / "protocol.json")
    saved = load(OUT / "pressure_exploratory.json")
    scenarios = {it["id"]: it["scenario"] for it in saved["scenarios"]}
    keep = sorted({s["seed"] for s in scenarios.values()})[:seeds]
    times = Counter()
    counts = Counter()
    paths = Counter()
    different = Counter()
    different_zones = Counter()
    for run in saved["runs"]:
        s = scenarios[run["scenario"]]
        mode = run["method"]
        if not mode.startswith("pressure_") or s["seed"] not in keep:
            continue
        s["zones"] = zones = {int(b): z for b, z in s["zones"].items()}
        pressure = pressure_for(s, design)
        policies = [cls(CONFIGS["budget_010"], pressure, mode)
                    for cls in (ReferencePolicy, PressureGuardedPolicy)]
        prev = s["initial"]
        admitted = {p: 0 for p in prev}
        for step in run["trace"]:
            t = step["t"]
            prev = {p: b for p, b in prev.items() if p not in step["departures"]}
            rows = state_rows(s, t, prev, admitted)
            for r in rows:
                p = r["pid"]
                spent = t-admitted[p] if p in prev else 0
                r["remaining_est_steps"] = design["forecast"][group(s["patients"][p]["scores"][0])][spent]
            n = len(zones)
            expected = objectives(rows, zones, prev, step["assignment"], pressure, True)
            order = (0, 1) if t % 2 == 0 else (1, 0)
            for i in ((1,) if saved_only else order):
                pol = policies[i]
                start = perf_counter()
                answer = pol(rows, zones, prev, s["move_budget"])
                times[n, i] += perf_counter()-start
                if i == 1:
                    different[n] += int(answer != step["assignment"])
                    different_zones[n] += int({p: zones[b] for p, b in answer.items()} !=
                                              {p: zones[b] for p, b in step["assignment"].items()})
                if (pol.last_audit != step["guard"] or
                        objectives(rows, zones, prev, answer, pressure, True) != expected):
                    raise AssertionError((run["scenario"], mode, t, i, expected, pol.last_audit))
            counts[n] += 1
            paths[n, policies[1].last_stats["path"]] += 1
            admitted.update({p: t for p in step["new"]})
            prev = step["assignment"]
    if not counts:
        raise ValueError("Empty replay")
    for n, cnt in sorted(counts.items()):
        print(n, cnt, "different bed and zone allocations", different[n], different_zones[n])
        if saved_only:
            print("Grouped mean ms, no live reference", round(times[n, 1]*1000/cnt, 4))
            continue
        print(n, cnt, "paired decisions, mean ms (reference, grouped), total speedup",
              round(times[n, 0]*1000/cnt, 4), round(times[n, 1]*1000/cnt, 4),
              round(times[n, 0]/times[n, 1], 2))
    print("paths", dict(paths))


if __name__ == "__main__":
    if "--replay" in sys.argv:
        parser = argparse.ArgumentParser()
        parser.add_argument("--replay", action="store_true")
        parser.add_argument("--seeds", type=int)
        parser.add_argument("--saved-only", action="store_true")
        args = parser.parse_args()
        replay(args.seeds, args.saved_only)
    else:
        unittest.main()
