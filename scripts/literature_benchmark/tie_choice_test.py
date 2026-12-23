"""Actual-bed oracle and optional timing for stable ties."""
from collections import Counter
from itertools import combinations, permutations
from pathlib import Path
from random import Random
from statistics import median
import sys
from time import perf_counter
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pressure_exact import PressureGuardedPolicy
from pressure_exact_test import objectives, row
from pressure_tie import TIE_RULES, TiePressurePolicy
from pressure_tie_test import tie
from stability_model import GuardConfig
from tie_choice import StableTieChoice


class StableTieTests(unittest.TestCase):
    def test_actual_beds(self):
        rng = Random(61105)
        pressure = {"A": 410, "B": 80}
        paths = Counter()
        for case in range(130):
            mode = "pressure_queue" if case%2 else "pressure_90"
            cfg = GuardConfig(regret_bp=2000, instant_cap_bp=4000, forecast_tie=bool(case%3))
            zones = dict(enumerate(rng.choices("ABC", k=rng.randrange(6))))
            rows = [dict(row(str(i), rng.choice("ABC"), rng.randrange(2), rng.randrange(1, 5)),
                         move_count=rng.randrange(3), wait_steps=rng.randrange(30),
                         tie_los_steps=rng.randrange(90), horizon_cost=rng.randrange(90),
                         correction_risk=rng.randrange(11), overflow_cost=rng.randrange(10),
                         release_cost=rng.randrange(11)) for i in range(rng.randrange(8))]
            n = min(len(rows), len(zones))
            m = rng.randint(0, n)
            prev = dict(zip([r["pid"] for r in rows[:m]], rng.sample(list(zones), m)))
            limit = rng.randrange(5)
            base = PressureGuardedPolicy(cfg, pressure, mode)
            base.total_occupied, base.total_regret = 12, 1
            default = base(rows, zones, prev, limit)
            fixed = objectives(rows, zones, prev, default, pressure, cfg.forecast_tie)
            alternatives = []
            for choice in combinations([r["pid"] for r in rows[m:]], n-m):
                for beds in permutations(zones, n):
                    assignment = dict(zip((*prev, *choice), beds))
                    if objectives(rows, zones, prev, assignment, pressure, cfg.forecast_tie) == fixed:
                        alternatives.append(assignment)
            for rule in TIE_RULES:
                pol = StableTieChoice(cfg, pressure, mode, rule)
                pol.total_occupied, pol.total_regret = 12, 1
                a = pol(rows, zones, prev, limit)
                def cost(b):
                    return tie(rule, rows, zones, prev, b, pressure)
                best = min(map(cost, alternatives))
                paths[pol.last_stats["path"]] += 1
                self.assertIn(a, alternatives)
                self.assertEqual(cost(a), best)
                self.assertEqual(pol.last_stats["tie_cost"], best)
                self.assertEqual(pol.last_stats["default_tie_cost"], cost(default))
                self.assertEqual(default == a, cost(default) == best)
                self.assertEqual(pol.last_audit, base.last_audit)
                self.assertEqual((pol.total_occupied, pol.total_regret),
                                 (base.total_occupied, base.total_regret))
                self.assertEqual(dict(pol.move_counts), {
                    r["pid"]: r["move_count"]+int(r["pid"] in prev and a[r["pid"]] != prev[r["pid"]])
                    for r in rows if r["pid"] in a})
        self.assertEqual(set(paths), {"default_constant", "default_equal", "improved"})

    def test_skip_constant_cost(self):
        with patch.object(TiePressurePolicy, "solve", side_effect=AssertionError("tie solve ran")), \
             patch.object(TiePressurePolicy, "__call__", side_effect=AssertionError("tie solve ran")):
            for rule in ("short", "fifo", "short_fifo"):
                rows = [dict(row(p, "A"), wait_steps=2) for p in "abc"]
                for n in (0, 1, 3, 4):
                    pol = StableTieChoice(GuardConfig(), {}, "pressure_queue", rule)
                    if n >= 3:
                        rows[0]["wait_steps"] = 3
                        rows[1]["tie_los_steps"] = 4
                    zones = dict(enumerate("A"*n))
                    a = pol.solve(rows, zones, {}, 2)
                    self.assertEqual(pol.last_stats["path"], "default_constant")
                    self.assertIsNone(pol.last_stats["tie_path"])
                    self.assertEqual(pol.last_stats["tie_cost"], tie(rule, rows, zones, {}, a, {}))

    def test_history_commit_and_failure(self):
        pol = StableTieChoice(GuardConfig(), {}, "pressure_queue", "repeat")
        zones = {1: "A", 2: "A", 3: "B"}
        rows = [row("a", "B"), row("b", "B")]
        prev = {"a": 1, "b": 2}
        a = pol(rows, zones, prev, 1)
        mover = next(p for p in prev if prev[p] != a[p])
        self.assertEqual(pol.move_counts[mover], 1)
        b = pol(rows, zones, prev, 1)
        self.assertEqual(pol.last_stats["path"], "improved")
        self.assertEqual(b[mover], prev[mover])
        self.assertEqual(dict(pol.move_counts), {"a": 1, "b": 1})
        before = (pol.total_occupied, pol.total_regret, pol.move_counts.copy(), pol.last_audit.copy())
        rows[0]["move_count"] = -1
        with self.assertRaises(ValueError):
            pol(rows, zones, prev, 1)
        self.assertEqual((pol.total_occupied, pol.total_regret, pol.move_counts, pol.last_audit), before)


def replay():
    """Time on paired archived inputs. No rolling outcomes evaluated here."""
    from benchmark_pressure_exact_confirmation import restored, state_sequence, equal_objectives
    from run_stability_benchmark import OUT, CONFIGS, pressure_for, load
    from evaluation import check_assignment

    saved = load(OUT / "pressure_exploratory.json")
    design = load(OUT / "protocol.json")
    scenarios = restored(saved)
    times = {rule: [] for rule in ("base", *TIE_RULES)}
    paths = {rule: Counter() for rule in TIE_RULES}
    for run in saved["runs"]:
        mode = run["method"]
        if not mode.startswith("pressure_") or not run["scenario"].endswith("40401"):
            continue
        s = scenarios[run["scenario"]]
        zones = s["zones"]
        pressure = pressure_for(s, design)
        history = Counter()
        for t, rows, prev, occupied, regret, step in state_sequence(s, run, design):
            for r in rows:
                # Synthetic diagnostic inputs, not calibrated predictions.
                rank = r["rank"]
                r.update(move_count=history[r["pid"]], overflow_cost=rank%10, release_cost=rank%11,
                         tie_los_steps=120-rank%90, horizon_cost=105-rank%50, correction_risk=1+rank%10)
            answers = {}
            for rule in (tuple(times) if t%2 else tuple(reversed(times))):
                init = (CONFIGS["budget_010"], pressure, mode)
                pol = PressureGuardedPolicy(*init) if rule == "base" else StableTieChoice(*init, rule)
                pol.total_occupied, pol.total_regret = occupied, regret
                start = perf_counter()
                a = pol(rows, zones, prev, s["move_budget"])
                times[rule].append((perf_counter()-start)*1000)
                f = check_assignment(rows, zones, prev, s["move_budget"], a)
                equal_objectives(a, f, pol.last_audit, step)
                answers[rule] = a
                if rule != "base":
                    paths[rule][pol.last_stats["path"]] += 1
                    if pol.last_stats["tie_cost"] != tie(rule, rows, zones, prev, a, pressure):
                        raise AssertionError("Wrong reported tie cost")
            base = answers.pop("base")
            for rule, a in answers.items():
                if a != base and (tie(rule, rows, zones, prev, a, pressure) >=
                                  tie(rule, rows, zones, prev, base, pressure)):
                    raise AssertionError("Perturbation without strict improvement")
            history.update(p for p, b in prev.items() if b != step["assignment"][p])
    if any(len(v) != 960 for v in times.values()):
        raise AssertionError("Incomplete timing sample")
    for name, values in times.items():
        print(name, len(values), "median ms", round(median(values), 4), dict(paths.get(name, {})))


if __name__ == "__main__":
    if sys.argv[1:] == ["--replay"]:
        replay()
    else:
        unittest.main()
