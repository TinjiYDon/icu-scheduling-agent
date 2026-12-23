"""Synthetic, independently checkable cases for the literature adapters."""
from itertools import combinations, permutations
from random import Random
import unittest

from evaluation import score_at, state_rows
from multistage_literature import solve_anticipatory
from multistage_microcase import cases, observations, patient


def paths_for(case, worlds=None):
    return [dict(patients=w["patients"], horizon=case["H"], root_tick=0,
                 initial=case["initial"], admitted=dict.fromkeys(case["initial"], 0))
            for w in (worlds or case["worlds"])]


def stage(path, zones, previous, admitted, M, t, mode, move_cost):
    """Actual bed oracle. No roster, cutoff or ward-flow code from the adapter."""
    choices = {}
    pts = path["patients"]
    live = {p:b for p,b in previous.items() if admitted[p]+pts[p]["service_steps"] > t}
    pending = sorted(p for p in pts if p not in admitted and pts[p]["arrival"] <= t)
    n = min(len(zones)-len(live), len(pending))
    weights = {p: 10+score_at(pts[p],t) for p in pending}
    best = sum(sorted(weights.values(), reverse=True)[:n])
    for new in combinations(pending,n):
        if sum(weights[p] for p in new) != best:
            continue
        who = list(live)+list(new)
        for beds in permutations(zones,len(who)):
            plan = dict(zip(who,beds))
            moves = sum(plan[p]!=b for p,b in live.items())
            if moves > M or (mode=="vanc" and t and moves):
                continue
            updated = {**admitted, **dict.fromkeys(new, t)}
            mismatch = sum(zones[b]!=pts[p]["zone"] for p,b in plan.items())
            cost = 10*(move_cost*moves+mismatch)
            if mode == "hifo":
                cost += sum(weights.values())-best
            elif t+1 == path["horizon"]:
                cost += 10*sum(updated[p]+pts[p]["service_steps"]-t-1 for p,b in plan.items()
                               if zones[b]!=pts[p]["zone"])
            if t+1<path["horizon"]:
                cost += min(stage(path,zones,plan,updated,M,t+1,mode,move_cost).values())
            yield_plan = tuple(sorted((p,zones[b]) for p,b in plan.items()))
            # Different lifts of the same ward assignment can differ in moves.
            if yield_plan not in choices or cost < choices[yield_plan]:
                choices[yield_plan] = cost
    return choices


class LiteratureTests(unittest.TestCase):
    def compare(self, case, rows, paths, mode, cost):
        if mode=="vanc":
            paths=paths[:1]
        zones, prev, M = case["zones"],case["initial"],case["M"]
        outcomes = [stage(w,zones,prev,w["admitted"],M,0,mode,cost) for w in paths]
        cost_by_root = {plan:sum(d[plan] for d in outcomes) / (10*len(paths)) for plan in outcomes[0]}
        plan,stats = solve_anticipatory(rows,zones,prev,M,paths,tick=0,admitted=paths[0]["admitted"],
                                       mode=mode,move_cost=cost,time_limit=5)
        self.assertEqual(stats["status"], "OPTIMAL")
        self.assertAlmostEqual(stats["objective"], min(cost_by_root.values()))
        self.assertAlmostEqual(stats["bound"], stats["objective"])
        key = tuple(sorted((p,zones[b]) for p,b in plan.items()))
        self.assertEqual(cost_by_root[key],min(cost_by_root.values()))

    def test_microcases(self):
        for case in cases():
            initial = case["initial"]
            rows,_,_ = observations(case,case["worlds"],0,initial,dict.fromkeys(initial,0))[0]
            for mode,cost in (("vanc",36),("hifo",3)):
                self.compare(case,rows,paths_for(case),mode,cost)

    def test_delay_and_history(self):
        # The incumbent is released at 5 (4 steps since admission at 1).
        # The queued patient arriving at 2 must start its full three-step
        # service once admitted at 5, even though the forecast ends at 6.
        prev,admitted = {"old":1},{"old":1}
        pts = [patient("old","A",1,4,old=True), patient("new","B",2,3,arrival=2)]
        path = dict(root_tick=4,horizon=6,patients={r["pid"]:r for r in pts},
                    initial=prev,admitted=admitted)
        rows = state_rows(path,4,prev,admitted)
        for mode,cost in (("vanc",3),("hifo",2.1)):
            actual,stats = solve_anticipatory(rows,{1:"A"},prev,1,[path],tick=4,
                                               admitted=admitted,mode=mode)
            self.assertEqual(actual,prev)
            self.assertAlmostEqual(stats["objective"],cost)
            self.assertTrue(stats["optimal"])
        path["patients"]["old"]["service_steps"]=3
        with self.assertRaises(ValueError):
            solve_anticipatory(rows,{1:"A"},prev,1,[path],tick=4,admitted=admitted)

    def test_forced_timeout(self):
        pts=[patient("old","B",1,2,old=True),patient("high","A",2,3,score=7),
             patient("low","B",3,2,score=2)]
        path=dict(root_tick=0,horizon=3,patients={r["pid"]:r for r in pts},
                  initial={"old":1},admitted={"old":0})
        rows=state_rows(path,0,path["initial"],path["admitted"])
        for mode in ("vanc","hifo"):
            actual,stats=solve_anticipatory(rows,{1:"A",2:"B"},path["initial"],1,[path],
                                             tick=0,admitted=path["admitted"],mode=mode,time_limit=0)
            self.assertEqual(actual,{"old":1,"high":2})
            self.assertTrue(stats["fallback"])
            self.assertIsNone(stats["objective"])
            self.assertFalse(stats["optimal"])

    def test_small_random(self):
        rng = Random(315)
        for trial in range(45):
            zones = dict(enumerate(rng.choices("ABC",k=rng.randint(1,3))))
            prev = {str(i):i for i in range(rng.randint(0,len(zones)))}
            people = [patient(str(i),rng.choice("ABC"),i+1,1,old=str(i) in prev,
                              score=rng.randrange(3),arrival=0 if str(i) in prev else rng.randrange(3))
                      for i in range(rng.randint(len(prev),5))]
            worlds = [dict(patients={p["pid"]:{**p,"service_steps":rng.randint(1,4)}
                                     for p in people}) for _ in range(2)]
            case = dict(zones=zones,initial=prev,M=rng.randrange(3),H=3,worlds=worlds)
            rows,_,_ = observations(case,worlds,0,prev,dict.fromkeys(prev,0))[0]
            for mode in ("vanc","hifo"):
                with self.subTest(i=trial,mode=mode):
                    self.compare(case,rows,paths_for(case),mode,rng.choice((1,3,36)))

    def test_varying_arrivals_and_score_paths(self):
        rng = Random(59931)
        for trial in range(350):
            zones = dict(enumerate(rng.choices("ABC", k=rng.randint(1,3))))
            prev = {str(i):i for i in range(rng.randint(0,len(zones)))}
            common = [patient(str(i),rng.choice("ABC"),i+1,1,old=str(i) in prev,
                              score=rng.randrange(3)) for i in range(rng.randint(len(prev),5))]
            worlds = []
            for _ in range(2):
                people = common + [patient(f"f{i}",rng.choice("ABC"),i+10,1,arrival=rng.randrange(1,4))
                                   for i in range(rng.randrange(4))]
                worlds.append(dict(patients={p["pid"]:{**p,"service_steps":rng.randint(1,5),
                    "scores":[p["scores"][0]]+[rng.randrange(3) for _ in range(3)]} for p in people}))
            case = dict(zones=zones,initial=prev,M=rng.randrange(3),H=rng.randint(1,4),worlds=worlds)
            rows,_,_ = observations(case,worlds,0,prev,dict.fromkeys(prev,0))[0]
            for mode in ("vanc","hifo"):
                with self.subTest(i=trial,mode=mode):
                    self.compare(case,rows,paths_for(case),mode,rng.choice((0,1,2,3,36)))


if __name__=="__main__":
    unittest.main()
