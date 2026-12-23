"""Synthetic regression cases for ward/class/score and ordinary credit safeguards."""
import unittest

from transfer_risk_flexible_solver import solve_transfer_risk
from transfer_risk_solver_test import case


def simple(rows, zones, prev, anchor, risk, *, credit=0, first_credit=0, counts=None):
    ids = {row["pid"] for row in rows}
    wards = set(zones.values())
    projection = dict(horizons=[1], weights=[1],
                      capacity={ward: list(zones.values()).count(ward) for ward in wards},
                      survival={p: [800] for p in ids},
                      queue_demand={p: [500] for p in ids-set(prev)},
                      arrival_high={ward: [0] for ward in wards},
                      arrival_total={ward: [0] for ward in wards}, risk=risk)
    return solve_transfer_risk(rows, zones, prev, anchor, len(prev), projection,
                               [0, 6, 12], {p: 0 for p in prev}, 1,
                               counts or {}, use_risk=True, credit=credit,
                               first_credit=first_credit)


def row(p, ward, score, *, initial=None, release=.3):
    return dict(pid=p, rank=1, zone=ward, score=score,
                initial_score=score if initial is None else initial,
                W=1000+100*score, arrival=0, clinical_cdf=[0., release, 1.])


class FlexibleTransferRiskTest(unittest.TestCase):
    def test_protected_equal_or_higher_replacement(self):
        zones = {1: "A", 2: "B"}
        anchor = {"p": 1, "q": 2}
        risk = {"p": {"A": 0, "B": 100}, "q": {"A": 0, "B": 9000}}
        for score, expected in ((4, anchor), (5, {"p": 2, "q": 1}), (6, {"p": 2, "q": 1})):
            with self.subTest(score=score):
                rows = [row("p", "A", 5), row("q", "A", score)]
                ans = simple(rows, zones, {}, anchor, risk)
                self.assertEqual(ans["assignment"], expected)
        rows = [row("p", "A", 3, initial=4), row("q", "A", 3)]
        self.assertEqual(simple(rows, zones, {}, anchor, risk)["assignment"], anchor)

    def test_paired_return_respects_threshold_class_and_limit(self):
        rows, zones, prev, anchor, projection = case(5)
        for score, initial, expected in ((4, 4, anchor), (5, 5, {"p": 2, "q": 1}),
                                          (3, 5, anchor)):
            rows[1].update(score=score, initial_score=initial, W=1000+100*score)
            ans = solve_transfer_risk(rows, zones, prev, anchor, 1, projection,
                                      [0, 6, 12], {"p": 0}, 1, {}, use_risk=True)
            self.assertEqual(ans["assignment"], expected)
        rows[1].update(score=5, initial_score=5, W=1500)
        ans = solve_transfer_risk(rows, zones, prev, anchor, 1, projection,
                                  [0, 6, 12], {"p": 0}, 1, {"p": 3}, use_risk=True)
        self.assertEqual(ans["assignment"], anchor)

    def test_first_credit_requires_actual_saving_and_eligible_destination(self):
        rows = [row("p", "A", 2), row("q", "B", 2), row("s", "A", 4)]
        zones = {1: "A", 2: "B", 3: "C"}
        prev = {"p": 2, "s": 1}
        anchor = {"p": 3, "q": 2, "s": 1}
        risk = {"p": {"A": 0, "B": 100, "C": 100},
                "q": {"A": 100, "B": 0, "C": 3500},
                "s": {"A": 0, "B": 100, "C": 100}}
        self.assertEqual(simple(rows, zones, prev, anchor, risk)["assignment"], anchor)
        ans = simple(rows, zones, prev, anchor, risk, credit=1, first_credit=1)
        self.assertEqual(ans["assignment"], {"p": 2, "q": 3, "s": 1})
        self.assertEqual(ans["first_credit_used"], 1)
        self.assertEqual(ans["result"]["R"], ans["reference"]["R"]-1)
        for release, wrong in ((.19, 3500), (.3, 3501)):
            rows[1]["clinical_cdf"] = [0., release, 1.]
            risk["q"]["C"] = wrong
            ans = simple(rows, zones, prev, anchor, risk, credit=1, first_credit=1)
            self.assertEqual(ans["assignment"], anchor)
            self.assertEqual(ans["first_credit_used"], 0)

    def test_ordinary_unpaired_credit_threshold(self):
        rows = [row("p", "A", 2, release=.3)]
        zones = {1: "A", 2: "B"}
        prev, anchor = {"p": 2}, {"p": 1}
        risk = {"p": {"A": 0, "B": 3500}}
        ans = simple(rows, zones, prev, anchor, risk, credit=1)
        self.assertEqual(ans["assignment"], prev)
        self.assertEqual(ans["unpaired"], ["p"])
        self.assertEqual(ans["first_credit_used"], 0)
        risk["p"]["B"] = 3501
        self.assertEqual(simple(rows, zones, prev, anchor, risk, credit=1)["assignment"], anchor)

    def test_first_credit_cannot_be_spent_without_a_saved_move(self):
        rows = [row("p", "A", 2), row("q", "B", 2)]
        zones = {1: "A", 2: "B"}
        anchor = {"p": 1, "q": 2}
        risk = {"p": {"A": 9000, "B": 100}, "q": {"A": 100, "B": 9000}}
        ans = simple(rows, zones, {}, anchor, risk, credit=1, first_credit=1)
        self.assertEqual(ans["assignment"], anchor)
        self.assertEqual(ans["first_credit_used"], 0)

    def test_no_credit_shared_with_another_ward_return(self):
        rows = [row("p", "A", 2), row("q", "D", 2)]
        zones = {1: "A", 2: "B", 3: "C", 4: "D"}
        prev, anchor = {"p": 2, "q": 3}, {"p": 1, "q": 4}
        risk = {p: {ward: 0 for ward in zones.values()} for p in prev}
        ans = simple(rows, zones, prev, anchor, risk, credit=1, first_credit=1)
        self.assertEqual(len(ans["unpaired"]), 1)
        self.assertEqual(len(ans["deferred"]), 1)
        self.assertEqual(ans["first_credit_used"], 0)


if __name__ == "__main__":
    unittest.main()
