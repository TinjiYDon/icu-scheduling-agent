"""Check exact preservation of StableTieChoice, including intertemporal state."""
from collections import Counter, defaultdict
from pathlib import Path
from random import Random
from statistics import median
import sys
from time import perf_counter
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pressure_exact_test import row
from pressure_tie import TIE_RULES, TiePressurePolicy
from pressure_tie_test import tie
from stability_model import GuardConfig
from tie_choice import StableTieChoice
from tie_choice_certified import CertifiedTieChoice


def compare(pair, rows, zones, prev, limit, reverse=False):
    answers = {}
    times = {}
    for i in ((1, 0) if reverse else (0, 1)):
        start = perf_counter()
        answers[i] = pair[i](rows, zones, prev, limit)
        times[i] = perf_counter()-start
    a, b = pair
    if answers[0] != answers[1] or a.last_audit != b.last_audit:
        raise AssertionError("Assignment or budget audit changed")
    if (a.total_regret, a.total_occupied, dict(a.move_counts)) != (
            b.total_regret, b.total_occupied, dict(b.move_counts)):
        raise AssertionError("Committed history changed")
    if any(a.last_stats[k] != b.last_stats[k] for k in
           ("default_tie_cost", "tie_cost", "tie_rule", "default_path")):
        raise AssertionError("Fourth cost or original path changed")
    if b.last_stats["path"] == "default_bound":
        if a.last_stats["path"] != "default_equal" or b.last_stats["tie_path"] is not None:
            raise AssertionError("Incorrect lower-bound shortcut")
    elif a.last_stats["path"] != b.last_stats["path"]:
        raise AssertionError("Unexpected choice path")
    if b.last_stats["lower_bound"] > b.last_stats["tie_cost"]:
        raise AssertionError("Lower bound exceeded optimum")
    return times, answers[1]


class CertificateTests(unittest.TestCase):
    def test_all_rules(self):
        rng = Random(781)
        seen = Counter()
        for turn in range(250):
            mode = "pressure_queue" if turn%2 else "pressure_90"
            cfg = GuardConfig(regret_bp=1200, instant_cap_bp=3000, forecast_tie=bool(turn%3))
            zones = dict(enumerate(rng.choices("ABC", k=rng.randrange(13))))
            rows = [dict(row(str(i), rng.choice("ABCD"), rng.randrange(3), rng.randrange(9)),
                         move_count=rng.randrange(3), wait_steps=rng.randrange(60),
                         tie_los_steps=rng.randrange(120), horizon_cost=rng.randrange(121),
                         correction_risk=rng.randrange(11), overflow_cost=rng.randrange(10),
                         release_cost=rng.randrange(11)) for i in range(rng.randrange(19))]
            m = rng.randint(0, min(len(rows), len(zones)))
            prev = dict(zip([r["pid"] for r in rows[:m]], rng.sample(list(zones), m)))
            limit = rng.choice([0, 1, 2, 8, 12])
            pressure = {"A": 420, "B": 300}
            for rule in TIE_RULES:
                pair = [cls(cfg, pressure, mode, rule) for cls in (StableTieChoice, CertifiedTieChoice)]
                for p in pair:
                    p.total_occupied, p.total_regret = 20, 1
                _, answer = compare(pair, rows, zones, prev, limit)
                self.assertEqual(pair[1].last_stats["tie_cost"], tie(rule, rows, zones, prev, answer, pressure))
                seen[pair[1].last_stats["path"]] += 1
        self.assertEqual(set(seen), {"default_constant", "default_bound", "default_equal", "improved"})

    def test_no_tie_solve(self):
        with patch.object(TiePressurePolicy, "__call__", side_effect=AssertionError("extra solve")), \
             patch.object(TiePressurePolicy, "solve", side_effect=AssertionError("extra solve")):
            for rule in TIE_RULES:
                pol = CertifiedTieChoice(GuardConfig(), {}, "pressure_queue", rule)
                rows = [dict(row("a", "A"), wait_steps=5, tie_los_steps=2),
                        dict(row("b", "B"), wait_steps=1, tie_los_steps=10)]
                self.assertEqual(pol(rows, {1: "A"}, {}, 1), {"a": 1})
                self.assertEqual(pol.last_stats["path"], "default_bound")

    def test_implicit_history(self):
        for rule in TIE_RULES:
            pair = [cls(GuardConfig(), {}, "pressure_queue", rule)
                    for cls in (StableTieChoice, CertifiedTieChoice)]
            for _ in range(4):
                compare(pair, [row("a", "B"), row("b", "B")], {1: "A", 2: "A", 3: "B"},
                        {"a": 1, "b": 2}, 1)

    def test_positive_retention_and_repeat_bounds(self):
        # Two initially mismatched incumbents, both moved before. Exactly
        # one can transfer to B. The matched third incumbent cannot move.
        rows = [dict(row(p, "B"), move_count=1, horizon_cost=5, correction_risk=3) for p in "ab"]
        rows.append(row("c", "A"))
        for rule in ("correction", "lookahead"):
            pair = [cls(GuardConfig(), {"A": 200}, "pressure_queue", rule)
                    for cls in (StableTieChoice, CertifiedTieChoice)]
            compare(pair, rows, dict(enumerate("AAAB")), {"a": 0, "b": 1, "c": 2}, 1)
            stats = pair[1].last_stats
            self.assertEqual(stats["path"], "default_bound")
            self.assertEqual(stats["retained_bound"], 15)
            self.assertEqual(stats["repeat_bound"], 10)
            self.assertEqual(stats["tie_cost"], 25)


def replay():
    """Use synthetic changing hints for a correctness test, not clinical evaluation."""
    from benchmark_pressure_exact_confirmation import restored, state_sequence
    from run_stability_benchmark import OUT, CONFIGS, pressure_for, load

    saved = load(OUT / "pressure_exploratory.json")
    design = load(OUT / "protocol.json")
    scenarios = restored(saved)
    paths, elapsed = defaultdict(Counter), defaultdict(list)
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
                rank = r["rank"]
                r.update(move_count=history[r["pid"]], overflow_cost=rank%10, release_cost=rank%11,
                         tie_los_steps=120-rank%90, horizon_cost=105-rank%50, correction_risk=1+rank%10)
            for rule in TIE_RULES:
                pair = [cls(CONFIGS["budget_010"], pressure, mode, rule)
                        for cls in (StableTieChoice, CertifiedTieChoice)]
                for p in pair:
                    p.total_occupied, p.total_regret = occupied, regret
                times, _ = compare(pair, rows, zones, prev, s["move_budget"], t%2)
                if pair[1].last_audit != step["guard"]:
                    raise AssertionError("Archived audit differs")
                paths[rule][pair[1].last_stats["path"]] += 1
                for i in (0, 1):
                    elapsed[rule, i].append(times[i]*1000)
            history.update(p for p, b in prev.items() if b != step["assignment"][p])
    for rule in TIE_RULES:
        if sum(paths[rule].values()) != 960:
            raise AssertionError("Incomplete replay")
        print(rule, "median ms before/after", [round(median(elapsed[rule, i]), 4) for i in (0, 1)],
              dict(paths[rule]))


if __name__ == "__main__":
    if sys.argv[1:] == ["--replay"]:
        replay()
    else:
        unittest.main()
