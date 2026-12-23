"""Bed identity tests, projected leaf checks and differential path tests."""
from collections import Counter
from random import Random
from unittest.mock import patch
import unittest
import waiting_model_test as tiny

from benchmark_certified_speed import online, stress, episode
from dual_waiting import improve
from dual_policy import DualPolicy, ForecastPool, factory
from certified_policy import bind, FastPressure
from waiting_model import WaitingPolicy
from multistage_policy import one_period
from certified_waiting import quota_options
from terminal_projection import project


def direct(*args):
    return improve(*args,counts=Counter(),terminal=False)


class Direct(WaitingPolicy):
    solve = bind(WaitingPolicy.solve,_improve=direct,PressureGuardedPolicy=FastPressure)
    __call__ = solve


class Physical(tiny.WaitingTests):
    def setUp(self):
        swap = patch.object(tiny,"WaitingPolicy",Direct)
        swap.start()
        self.addCleanup(swap.stop)


class Specific(unittest.TestCase):
    def test_random(self):
        rng = Random(61803)
        events = Counter()
        def compact(rows,zones,prev,ref,cost,ordinary,cutoff,cap,age_guard,pressure,
                    forecast,rmax,dmax,stats):
            options = quota_options(rows,ref,ordinary,cutoff,cap,prev,age_guard,cost)
            result = project(rows,zones,prev,ref,cost,ordinary,options,rmax,dmax)
            self.assertIsNotNone(result)
            stats["path"] = "projected"
            return result
        class Projected(WaitingPolicy):
            solve = bind(WaitingPolicy.solve,_improve=compact)
            __call__ = solve
        for j in range(1000):
            n = rng.randrange(2,21)
            zones = dict(enumerate(rng.choices("ABC",k=n)))
            rows = [tiny.patient(str(i),rng.choice("ABCD"),rng.randrange(4),rng.randint(-5,6),
                                 rng.randrange(10),rng.randrange(4),rng.randrange(1,7))
                    for i in range(n+rng.randint(1,10))]
            rng.shuffle(rows)
            k = rng.randrange(n)
            prev = dict(zip([r["pid"] for r in rows[:k]],rng.sample(list(zones),k)))
            m = rng.randrange(n+1)
            pressure = {"A":100,"B":250}
            p,q = [factory(events,z)(pressure,1000,0,4,0) for z in (False,True)]
            a,b = [cls(p.config,pressure,loss_limit=1,loss_budget_bp=2500)
                   for cls in (WaitingPolicy,Projected)]
            for pol in (a,b):
                pol.total_occupied,pol.total_low_admitted = 1000,4
            plans = [pol(rows,zones,prev,m) for pol in (a,p,q,b)]
            self.assertEqual(plans[0],plans[1])
            self.assertEqual(p.last_audit,a.last_audit)
            for alternate in plans[2:]:
                self.assertEqual(one_period(rows,zones,prev,plans[0],pressure),
                                 one_period(rows,zones,prev,alternate,pressure))
            for key in ("waiting_cost","raw_loss_score","moves","mismatch"):
                self.assertEqual(a.last_audit[key],b.last_audit[key])
        print("1000 random",dict(events),flush=True)
        self.assertGreater(events["dual_try"],0)
        self.assertGreater(events["terminal_projection"],0)

    def test_paths(self):
        online.init()
        with ForecastPool(online.DESIGN,online.WAIT) as pool:
            def checked(*args):
                return DualPolicy(*args,pool=pool,verify_paths=True)
            run = bind(episode,CertifiedPolicy=checked)
            rows = run("path_check",stress(80,789,"equal"),steps=20)
            print("path checks",sum(r.get("forecast_paths",0) for r in rows),flush=True)


if __name__=="__main__":
    unittest.main(verbosity=2)

