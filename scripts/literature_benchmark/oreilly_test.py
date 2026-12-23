"""Independent item-by-item checks for the count-based reproduction and ICU adapter."""
from __future__ import annotations

import random
import unittest
from collections import Counter

import numpy as np

if __package__:
    from .oreilly import CAPACITY, PREFERENCES, allocate_counts, oreilly_policy
else:
    from oreilly import CAPACITY, PREFERENCES, allocate_counts, oreilly_policy


def _reference_day(before, queue, limit):
    """Direct transcription of the loops. Track deferred transfers by source."""
    n = before.copy()
    pending = np.zeros_like(n)
    transfers = 0
    for i, order in enumerate(PREFERENCES):
        for g in reversed(order):
            for _ in range(pending[g, i]):
                h = next(h for h in order if sum(n[h]) < CAPACITY[h])
                assert g != h
                n[h, i] += 1
        for _ in range(queue[i]):
            for g in order:
                if sum(n[g]) < CAPACITY[g]:
                    n[g, i] += 1
                    break
                if transfers < limit and sum(n[g, i+1:]):
                    j = max(j for j in range(i+1, 5) if n[g, j])
                    n[g, j] -= 1
                    n[g, i] += 1
                    pending[g, j] += 1
                    transfers += 1
                    break
            else:
                raise AssertionError("No legal admission")
    return n, transfers


class TestOreilly(unittest.TestCase):
    def test_example_one_action_map_and_costs(self):
        """Appendix C (37),(73). Example 1 has its own actions, unlike Example 2."""
        # Occupancy: 0=empty, 1 or 2=patient type. Last component lists arrivals.
        states = [(0, 0, q) for q in [(), (1,), (2,), (1, 1), (1, 2), (2, 2)]]
        states += [(a, b, q) for a, b in [(1, 0), (2, 0), (0, 1), (0, 2)]
                   for q in [(), (1,), (2,)]]
        states += [(a, b, ()) for b in (1, 2) for a in (1, 2)]
        expected = [1, 7, 16, 19, 21, 22, 7, 19, 21, 10, 20, 22,
                    13, 19, 20, 16, 21, 22, 19, 20, 21, 22]
        for s, (a, b, q) in enumerate(states, 1):
            for action in (1, 2):
                beds = [a, b]
                moved = 0
                for i in q:
                    target = i-1
                    if (action == 2 and beds[target] not in (0, i)
                            and beds[1-target] == 0):
                        beds[1-target], beds[target] = beds[target], 0
                        moved += 1
                    beds[target if not beds[target] else 1-target] = i
                post = states.index((*beds, ())) + 1
                switch = action == 2 and s in (11, 15)
                self.assertEqual(post, 21 if switch else expected[s-1])
                # Evaluate in tenths. Formula (73) versus the actual decisions.
                actual = 10*len(q) + 2*((beds[0] == 2) + (beds[1] == 1)) + 11*moved
                base = 20*(s in (4,5,6)) + 10*(s in (2,3,8,9,11,12,14,15,17,18))
                penalty = 2*(s in (4,6,8,10,12,13,14,18,19,22))
                penalty += 11 if switch else 4*(s in (11,15,20))
                self.assertEqual(actual, base + penalty)

    def test_reference(self):
        rng = np.random.default_rng(781)
        start = np.stack([rng.multinomial(c, [0.18]*5+[0.1], size=250)[:, :5]
                          for c in CAPACITY], axis=1)
        queue = rng.multinomial(sum(CAPACITY) - start.sum(axis=(1, 2)), [0.2]*5)
        for limit in (0, 1, 4, 10):
            result, moves = allocate_counts(start.copy(), queue, limit)
            for a, q, b, m in zip(start, queue, result, moves):
                expected, expected_m = _reference_day(a, q, limit)
                np.testing.assert_array_equal(expected, b)
                self.assertEqual(m, expected_m)

    def test_icu_move(self):
        rows = [dict(pid="old", W=1100, arrival=0, rank=1, zone="B"),
                dict(pid="new", W=1400, arrival=1, rank=2, zone="A")]
        self.assertEqual(oreilly_policy(rows, {1:"A", 2:"B"}, {"old":1}, 0),
                         {"old":1, "new":2})
        self.assertEqual(oreilly_policy(rows, {1:"A", 2:"B"}, {"old":1}, 1),
                         {"old":2, "new":1})

    def test_icu_random(self):
        rng = random.Random(782)
        for _ in range(1000):
            zones = {b: rng.choice("ABCD") for b in range(rng.randrange(31))}
            rows = [dict(pid=str(i), W=1000+100*rng.randrange(13),
                         arrival=rng.randrange(9), rank=i, zone=rng.choice("ABCDE"))
                    for i in range(rng.randrange(41))]
            rng.shuffle(rows)
            n = rng.randint(0, min(len(rows), len(zones)))
            previous = dict(zip((x["pid"] for x in rows), rng.sample(list(zones), n)))
            limit = rng.randrange(4)
            chosen = oreilly_policy(rows, zones, previous, limit)
            self.assertEqual(chosen, oreilly_policy(rows[::-1], zones, previous, limit))
            self.assertTrue(set(previous) <= chosen.keys())
            self.assertTrue(set(chosen.values()) <= zones.keys())
            self.assertTrue(all(c == 1 for c in Counter(chosen.values()).values()))
            self.assertEqual(len(chosen), min(len(rows), len(zones)))
            self.assertLessEqual(sum(chosen[p] != b for p, b in previous.items()), limit)
            ranked = sorted((x for x in rows if x["pid"] not in previous),
                            key=lambda x: (-x["W"], x["arrival"], x["rank"]))
            self.assertEqual(set(chosen)-set(previous), {x["pid"] for x in ranked[:len(zones)-n]})


if __name__ == "__main__":
    unittest.main()
