"""Regression checks for a fixed-roster same-ward deferral and credit guard."""
import unittest

from transfer_risk_solver import solve_transfer_risk


def case(score=3, newcomer=True):
    rows = [dict(pid="p", rank=1, zone="A", score=score, initial_score=score, W=1000+100*score,
                 arrival=0, clinical_cdf=[0., .8, 1.])]
    if newcomer:
        rows.append(dict(pid="q", rank=2, zone="A", score=score, initial_score=score, W=1000+100*score,
                         arrival=1, clinical_cdf=[0., .1, 1.]))
    zones, prev, anchor = {1: "A", 2: "B"}, {"p": 2}, {"p": 1}
    if newcomer:
        anchor["q"] = 2
    proj = dict(horizons=[1], weights=[1], capacity={"A": 1, "B": 1},
                survival={r["pid"]: [800] for r in rows},
                queue_demand={"q": [500]} if newcomer else {},
                arrival_high={"A": [0], "B": [0]}, arrival_total={"A": [0], "B": [0]},
                risk={r["pid"]: {"A": 0, "B": 1000 if r["pid"] == "p" else 8000} for r in rows})
    return rows, zones, prev, anchor, proj


class TransferRiskTest(unittest.TestCase):
    def solve(self, score=3, newcomer=True, credit=0, counts=None):
        rows, zones, prev, anchor, q = case(score, newcomer)
        return solve_transfer_risk(rows, zones, prev, anchor, 1, q, [0, 6, 12], {"p": 0}, 1,
                                   counts or {}, use_risk=True, credit=credit)

    def test_same_group_same_ward_replacement(self):
        for score in (3, 5):
            with self.subTest(score=score):
                a = self.solve(score)
                self.assertEqual(a["assignment"], {"p": 2, "q": 1})
                self.assertEqual(a["result"]["R"], 0)
                self.assertEqual(a["result"]["D"], a["reference"]["D"])
                self.assertEqual(a["deferred"], ["p"])
                self.assertFalse(a["unpaired"])

    def test_no_unpaired_high_credit(self):
        a = self.solve(5, newcomer=False, credit=1)
        self.assertEqual(a["assignment"], {"p": 1})

    def test_ordinary_credit_and_limit(self):
        self.assertEqual(self.solve(newcomer=False)["assignment"], {"p": 1})
        a = self.solve(newcomer=False, credit=1)
        self.assertEqual(a["assignment"], {"p": 2})
        self.assertEqual(a["unpaired"], ["p"])
        self.assertEqual(self.solve(credit=1, counts={"p": 3})["assignment"], {"p": 1, "q": 2})

    def test_first_credit_cannot_waive_unpaired_return(self):
        pref={"p":"A","q":"A","r":"D","s":"D"}
        rows=[dict(pid=p,rank=i+1,zone=g,score=3,initial_score=3,W=1300,arrival=0,clinical_cdf=[0.,.1,1.])
              for i,(p,g) in enumerate(pref.items())]
        zones={1:"A",2:"B",3:"C",4:"D"};prev={"p":2,"s":4};anchor={"p":1,"q":3,"r":2,"s":4}
        q=dict(horizons=[1],weights=[1],capacity={g:1 for g in zones.values()},survival={p:[990] for p in pref},
               queue_demand={p:[500] for p in ("q","r")},arrival_high={g:[0] for g in zones.values()},
               arrival_total={g:[0] for g in zones.values()},risk={p:{g:0 if g==pref[p] else 500 for g in zones.values()} for p in pref})
        q["risk"]["r"]["C"]=9900
        a=solve_transfer_risk(rows,zones,prev,anchor,1,q,[0,6,12],{"p":0,"s":0},1,{},use_risk=True,credit=1,first_credit=1)
        if a["assignment"]["p"]==2:
            self.assertEqual(a["assignment"]["q"],1)
        self.assertEqual(a["first_credit_used"],0)


if __name__ == "__main__":
    unittest.main()
