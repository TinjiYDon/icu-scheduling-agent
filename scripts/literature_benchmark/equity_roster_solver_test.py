"""Independent physical-bed enumeration, no cohort data or future observations."""
from itertools import permutations
from random import Random
import unittest

from equity_roster_solver import solve_equity_roster, equity_values


def cases():
    rng = Random(31853)
    for _ in range(180):
        n = rng.randint(2, 6)
        zones = {b: "ABC"[b % 3] for b in range(n)}
        pressure = {g: rng.randint(0, 500) for g in "ABC"}
        k = rng.randint(0, n)
        count = rng.randint(max(k, n - 1), n + 1)
        prev = {p: p for p in range(k)}
        admitted = {p: rng.randint(0, 6) for p in prev}
        moves = {p: rng.randint(0, 5) for p in prev}
        rows, burden = [], {}
        for p in range(count):
            current = rng.randrange(2, 6)
            initial = rng.randrange(1, 6)
            length = rng.randrange(8, 26)
            rows.append(dict(pid=p, zone=rng.choice("ABC"), score=current, W=1000+100*current,
                             initial_score=initial, clinical_cdf=[min(h/length, 1) for h in range(26)]))
            remaining = length - (6 - admitted.get(p, 6))
            burden[p] = round(100 * sum(max(0, remaining-h) / remaining for h in range(12)))
        roster = range(min(n, count))
        plans = []
        for beds in permutations(zones, len(roster)):
            plan = dict(zip(roster, beds))
            moved = {p for p in prev if plan[p] != prev[p]}
            if any(zones[prev[p]] in (rows[p]["zone"], zones[plan[p]]) for p in moved):
                continue
            matched = {p for p in roster if rows[p]["zone"] == zones[plan[p]]}
            cost = sum((100+pressure[zones[plan[p]]])*burden[p] for p in set(roster)-matched)
            cost += sum(10000 * (min(3, moves[p])+int(6-admitted[p] <= 3)) for p in moved)
            plans.append((plan, moved, matched, cost))
        yield rows, zones, prev, pressure, admitted, moves, plans, rng.choice(plans)


class TestEquity(unittest.TestCase):
    def test_move_priorities(self):
        # Both incumbents want C, whose only bed is occupied by a matched patient.
        # Exactly one must transfer from A to B to accommodate a newcomer in A.
        rows = [dict(pid=p, score=s, W=1000+100*s, zone=z, initial_score=initial,
                     clinical_cdf=[0., 1.])
                for p, (s, initial, z) in enumerate([(4, 3, "C"), (3, 3, "C"),
                                                     (2, 2, "A"), (3, 3, "C")])]
        zones = {0: "A", 1: "A", 2: "B", 3: "C"}
        prev = {0: 0, 1: 1, 3: 3}
        move_high = {0: 2, 1: 1, 2: 0, 3: 3}
        move_low = {0: 0, 1: 2, 2: 1, 3: 3}
        tail = (1, {}, [0, 24], {0: 0, 1: 0, 3: 0}, 5, {1: 3})
        def run(anchor, **kw):
            return solve_equity_roster(rows, zones, prev, anchor, *tail, **kw)
        self.assertEqual(run(move_low, move_mode="free")["assignment"], move_high)
        self.assertEqual(run(move_low)["assignment"], move_low)
        self.assertEqual(run(move_high)["assignment"], move_high)
        self.assertEqual(run(move_high, high_penalty=30000)["assignment"], move_high)  # tie
        self.assertEqual(run(move_high, high_penalty=30001)["assignment"], move_low)
        self.assertEqual(run(move_high, lex_high=True)["assignment"], move_low)
        # Once both have current score <4, only the union guard can block the move.
        rows[0].update(score=3, initial_score=4, W=1300)
        self.assertEqual(run(move_low)["assignment"], move_low)
        self.assertEqual(run(move_high, lex_high=True)["assignment"], move_low)

    def test_bounded_match_shift(self):
        rows = [dict(pid=p, score=s, W=1000+100*s, zone="A", clinical_cdf=[0., cdf, 1.])
                for p, (s, cdf) in enumerate([(4, 0.), (4, 0.), (3, 1.), (3, 1.)])]
        args = (rows, {0: "A", 1: "A", 2: "B", 3: "B"}, {}, {0:2, 1:3, 2:0, 3:1},
                0, {}, [0, 1, 20], {}, 0, {})
        for mode, slack, expected in [("exact", 0, 0), ("bounded", 1, 1), ("free", 0, 2)]:
            out = solve_equity_roster(*args, match_mode=mode, lower_match_slack=slack)
            self.assertEqual((out["high_matches"], out["lower_matches"]), (expected, 2-expected))

    def test_exhaustive(self):
        improved = 0
        for rows, zones, prev, pressure, admitted, moves, plans, anchor in cases():
            default, old_moves, old_matches, old_cost = anchor
            high = {p for p in default if rows[p]["score"] >= 4}
            protected = high | {p for p in default if rows[p]["initial_score"] >= 4}
            tail = (pressure, list(range(26)), admitted, 6, moves)
            for match, motion, slack, penalty, lex in [
                    ("exact", "cap", 0, 0, False), ("exact", "cap", 0, 0, True),
                    ("exact", "free", 0, 200000, False), ("bounded", "cap", 1, 20000, False),
                    ("free", "free", 0, 0, False), ("free", "cap", 0, 0, True)]:
                options = dict(high_penalty=penalty, lex_high=lex)
                result = solve_equity_roster(
                    rows, zones, prev, default, len(prev), *tail, match_mode=match, move_mode=motion,
                    lower_match_slack=slack, high_move_slack=slack, **options)
                candidates = {}
                for plan, moved, matched, cost in plans:
                    if len(moved) != len(old_moves) or len(matched) != len(old_matches):
                        continue
                    if (old_matches & protected) - matched:
                        continue
                    if match != "free" and len((matched-old_matches) & protected) > slack:
                        continue
                    if motion == "cap" and any(len(moved & g) > len(old_moves & g)+slack
                                                for g in (high, protected)):
                        continue
                    obj = ((len(moved & high), len(moved & protected), cost) if lex else
                           (cost + penalty*len(moved & high),))
                    candidates[tuple(plan.items())] = obj
                best = min(candidates.values())
                self.assertEqual(result["status"], "OPTIMAL")
                self.assertEqual(result["objective"], best)
                self.assertEqual(candidates[tuple(sorted(result["assignment"].items()))], best)
                self.assertEqual(result["anchor"]["exposure"], old_cost)
                self.assertEqual(result["anchor"], equity_values(rows, zones, prev, default, *tail, **options))
                values = equity_values(rows, zones, prev, result["assignment"], *tail, **options)
                self.assertEqual(values, {k: result[k] for k in values})
                improved += best < result["anchor"]["objective"]
        self.assertGreater(improved, 5)

    def test_reject_uncertified_anchor(self):
        rows, zones, prev, pressure, admitted, moves, plans, anchor = next(cases())
        tail = (pressure, list(range(26)), admitted, 6, moves)
        for options in [dict(match_mode="misspelled"), dict(move_mode="unknown"),
                        dict(high_penalty=-1), dict(high_move_slack=0.5)]:
            with self.assertRaises(ValueError):
                solve_equity_roster(rows, zones, prev, anchor[0], len(prev), *tail, **options)
        rows = [dict(pid=p, zone="A", score=3, W=1300, clinical_cdf=[0., 1.]) for p in (0, 1)]
        with self.assertRaises(ValueError):
            solve_equity_roster(rows, {0:"A", 1:"A"}, {0:0}, {0:1, 1:0}, 1, {}, [0,1], {0:0}, 0, {})


if __name__ == "__main__":
    unittest.main()
