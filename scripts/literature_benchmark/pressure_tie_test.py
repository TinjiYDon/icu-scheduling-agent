"""Independent actual-bed enumeration of all four objective levels.

Optional --replay uses synthetic varying hint fields on archived states
to stress class equivalence and solver speed, not to measure policy gains.
"""
from collections import Counter, defaultdict
from itertools import combinations, permutations
from pathlib import Path
from random import Random
from statistics import median
import sys
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pressure_exact_test import row, objectives
from pressure_exact import PressureGuardedPolicy
from pressure_tie import TIE_RULES, TiePressurePolicy
from stability_model import GuardConfig


def tie(rule, rows, zones, prev, assignment, pressure):
    cutoff = min((r["W"] for r in rows if r["pid"] in assignment and r["pid"] not in prev),
                 default=None)
    length = age = repeats = future = correction = overflow = release = 0
    for r in rows:
        p = r["pid"]
        if p not in assignment:
            continue
        los = r.get("tie_los_steps", max(1, r["remaining_est_steps"]))
        if p not in prev and r["W"] == cutoff:
            length += los
            age += r.get("wait_steps", 0)
        if p in prev and prev[p] != assignment[p] and r.get("move_count", 0) > 0:
            repeats += 1
        dest = zones[assignment[p]]
        if r["zone"] != dest:
            if p not in prev and r["W"] == cutoff:
                overflow += r.get("overflow_cost", 0)
                release += r.get("release_cost", 0)
            horizon = r.get("horizon_cost", los)
            future += horizon * (1 + pressure.get(dest, 0)//100)
            correction += horizon * r.get("correction_risk", 1)
    return dict(short=length, fifo=-age, short_fifo=length-age, repeat=repeats,
                short_repeat=length+repeats, lookahead=length+future+10*repeats,
                correction=length+correction+10*repeats, overflow=overflow,
                overflow_release=overflow+release)[rule]


class TieTests(unittest.TestCase):
    def test_modes(self):
        self.assertEqual(set(TIE_RULES), {"short", "fifo", "short_fifo", "repeat",
                                         "short_repeat", "lookahead", "correction",
                                         "overflow", "overflow_release"})
        with self.assertRaises(ValueError):
            TiePressurePolicy(GuardConfig(), {}, "pressure_queue", "bad_rule")
        with self.assertRaises(ValueError):
            TiePressurePolicy(GuardConfig(), {}, "bad_gate", "short")

    def test_tiny(self):
        rng = Random(119)
        pressure = {"A": 370, "B": 250}
        for turn in range(180):
            mode = ("pressure_queue", "pressure_90")[turn%2]
            cfg = GuardConfig(regret_bp=2500, instant_cap_bp=5000, forecast_tie=bool(turn%3))
            zones = dict(enumerate(rng.choices("ABC", k=rng.randrange(6))))
            rows = [dict(row(str(j), rng.choice("ABCD"), rng.randrange(3), rng.randrange(8)),
                         wait_steps=rng.randrange(60), move_count=rng.randrange(3),
                         horizon_cost=rng.randrange(121), tie_los_steps=rng.randrange(121),
                         correction_risk=rng.randrange(11), overflow_cost=rng.randrange(10),
                         release_cost=rng.randrange(11)) for j in range(rng.randrange(8))]
            rng.shuffle(rows)
            n = min(len(zones), len(rows))
            m = rng.randint(0, n)
            prev = dict(zip([r["pid"] for r in rows[:m]], rng.sample(list(zones), m)))
            limit = rng.choice((0, 1, 2, 3, 8))
            reference = PressureGuardedPolicy(cfg, pressure, mode)
            reference.total_occupied, reference.total_regret = 16, 2
            reference(rows, zones, prev, limit)
            feasible = []
            for subset in combinations([r["pid"] for r in rows[m:]], n-m):
                for beds in permutations(zones, n):
                    a = dict(zip((*prev, *subset), beds))
                    w, r, d, h = objectives(rows, zones, prev, a, pressure, cfg.forecast_tie)
                    if r <= limit:
                        feasible.append(((-w, r, d, h), a))
            best = min(v[0] for v, a in feasible)
            feasible = [(v, a) for v, a in feasible if v[0] == best]
            d0 = min(v[2] for v, a in feasible if v[1] == 0)
            dstar = min(v[2] for v, a in feasible)
            gate = len(rows) > len(zones) if mode == "pressure_queue" else 10*n >= 9*len(zones)
            upper = min(d0, dstar + (0 if gate else min((16+n)//4-2, (n+1)//2)))
            for rule in TIE_RULES:
                policy = TiePressurePolicy(cfg, pressure, mode, rule)
                policy.total_occupied, policy.total_regret = 16, 2
                a = policy(rows, zones, prev, limit)
                self.assertEqual(policy.last_audit, reference.last_audit)
                w, r, d, h = objectives(rows, zones, prev, a, pressure, cfg.forecast_tie)
                t = tie(rule, rows, zones, prev, a, pressure)
                self.assertEqual(policy.last_stats["tie_cost"], t)
                opt = min((*v, tie(rule, rows, zones, prev, b, pressure))
                          for v, b in feasible if v[2] <= upper)
                self.assertEqual((-w, r, d, h, t), opt, (turn, rule))

    def test_history_and_age(self):
        zones = {1: "A", 2: "A", 3: "B"}
        rows = [row("a", "B"), row("b", "B")]
        pol = TiePressurePolicy(GuardConfig(), {}, "pressure_queue", "repeat")
        prev = {"a": 1, "b": 2}
        first = pol(rows, zones, prev, 1)
        mover = next(p for p in prev if first[p] != prev[p])
        second = pol(rows, zones, prev, 1)
        self.assertEqual(second[mover], prev[mover])
        self.assertEqual(pol.last_stats["tie_cost"], 0)
        for r in rows:
            r["move_count"] = 1
        pol(rows, zones, prev, 1)
        self.assertEqual(pol.last_stats["tie_cost"], 1)
        waiting = [dict(row(p, "A"), wait_steps=age) for p, age in [("a", 1), ("b", 2)]]
        for rule in TIE_RULES:
            pol = TiePressurePolicy(GuardConfig(), {}, "pressure_90", rule)
            self.assertEqual(pol(waiting, {1: "A"}, {}, 1), {"b": 1})

    def test_overflow_only_on_mismatched_cutoff_admission(self):
        rows = [dict(row("a", "B"), overflow_cost=1, release_cost=9),
                dict(row("b", "B"), overflow_cost=2, release_cost=0),
                dict(row("c", "B", 1), overflow_cost=9, release_cost=9),
                dict(row("d", "B"), overflow_cost=9, release_cost=9)]
        for name, chosen, value in (("overflow", "a", 1), ("overflow_release", "b", 2)):
            pol = TiePressurePolicy(GuardConfig(), {}, "pressure_queue", name)
            a = pol(rows, dict(enumerate("AAA")), {"d": 0}, 0)
            self.assertEqual(set(a), {"c", "d", chosen})
            self.assertEqual(pol.last_stats["tie_cost"], value)
            pol(rows, dict(enumerate("ABB")), {"d": 0}, 0)
            self.assertEqual(pol.last_stats["tie_cost"], 0)

    def test_large_and_high_cost(self):
        n = 160
        zones = dict(enumerate("AB" * (n//2)))
        rows = [dict(row(str(i), "BA"[i%2], 0, 100), move_count=i%4//2,
                     correction_risk=10, horizon_cost=120, tie_los_steps=120)
                for i in range(n)]
        prev = {str(i): i for i in range(n)}
        pol = TiePressurePolicy(GuardConfig(), {"A": 500}, "pressure_90", "correction")
        answer = pol(rows, zones, prev, 16)
        self.assertEqual(pol.last_stats["tie_cost"], 144*1200)
        self.assertEqual(pol.last_audit["minimum_mismatch"], 144)
        self.assertTrue(all(rows[int(p)]["move_count"] == 0 for p in prev if answer[p] != prev[p]))
        many = [dict(row(str(i), "A"), wait_steps=i, tie_los_steps=i%125) for i in range(1200)]
        pol = TiePressurePolicy(GuardConfig(), {}, "pressure_queue", "short_fifo")
        ans = pol(many, zones, {}, 16)
        self.assertEqual(pol.last_stats["groups"], 1)
        self.assertEqual(pol.last_stats["tie_cost"], sum(sorted(i%125-i for i in range(1200))[:n]))
        rows = [dict(row("x", "A", remaining=10**6), tie_los_steps=10**9),
                dict(row("y", "B", remaining=10**6), tie_los_steps=10**9+1)]
        pol = TiePressurePolicy(GuardConfig(), {"C": 500}, "pressure_queue", "short")
        self.assertEqual(pol(rows, {1: "C"}, {}, 1), {"x": 1})
        self.assertEqual(pol.last_stats["tie_cost"], 10**9)
        self.assertTrue(pol.last_stats["staged"])
        self.assertEqual(pol.last_stats["path"], "locked_cp")


def replay():
    from benchmark_pressure_exact_confirmation import restored, state_sequence, equal_objectives
    from evaluation import check_assignment
    from run_stability_benchmark import OUT, CONFIGS, pressure_for, load

    saved = load(OUT / "pressure_exploratory.json")
    design = load(OUT / "protocol.json")
    scenarios = restored(saved)
    elapsed = defaultdict(list)
    for run in saved["runs"]:
        mode = run["method"]
        if not mode.startswith("pressure_") or not run["scenario"].endswith("40401"):
            continue
        s = scenarios[run["scenario"]]
        zones = s["zones"]
        pressure = pressure_for(s, design)
        history = Counter()
        for _, rows, previous, occupied, regret, step in state_sequence(s, run, design):
            for r in rows:
                rank = r["rank"]
                r.update(move_count=history[r["pid"]], overflow_cost=rank%10, release_cost=rank%11,
                         tie_los_steps=120-rank%90, horizon_cost=105-rank%50, correction_risk=1+rank%10)
            for rule in ("base", *TIE_RULES):
                init = (CONFIGS["budget_010"], pressure, mode)
                pol = PressureGuardedPolicy(*init) if rule == "base" else TiePressurePolicy(*init, rule)
                pol.total_occupied, pol.total_regret = occupied, regret
                start = perf_counter()
                a = pol(rows, zones, previous, s["move_budget"])
                elapsed[rule].append((perf_counter()-start)*1000)
                f = check_assignment(rows, zones, previous, s["move_budget"], a)
                equal_objectives(a, f, pol.last_audit, step)
                if rule != "base":
                    cost = tie(rule, rows, zones, previous, a, pressure)
                    archived = tie(rule, rows, zones, previous, step["assignment"], pressure)
                    if cost != pol.last_stats["tie_cost"] or cost > archived:
                        raise AssertionError("Fourth objective inconsistent or worse than a known feasible tie")
            history.update(p for p, b in previous.items() if b != step["assignment"][p])
    if len(elapsed) != len(TIE_RULES)+1 or any(len(v) != 960 for v in elapsed.values()):
        raise AssertionError("Incomplete replay")
    print("960 paired states, median ms per rule", {k: round(median(v), 4) for k, v in elapsed.items()})


if __name__ == "__main__":
    if sys.argv[1:] == ["--replay"]:
        replay()
    else:
        unittest.main()
