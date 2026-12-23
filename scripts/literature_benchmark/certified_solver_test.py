"""Physical enumerations, same-bed differential checks and failure guards."""
from collections import Counter
from itertools import combinations, product
from random import Random
import unittest
from unittest.mock import patch

import waiting_model_test as oracle
from balanced_proactive_solver import solve_proactive
from balanced_proactive_solver_test import brute, cases
from benchmark_certified_speed import normalized
from certified_placement import solve_final, no_negative_cycle
from certified_policy import CertifiedWaiting, lift, DecisionCache
from certified_waiting import quota_options, unique_allocation
from exact import _assign_beds
from multistage_frontier import generate_candidates
from ortools.graph.python import min_cost_flow
from stability_model import GuardConfig
from waiting_model import WaitingPolicy


class BedOracle(oracle.WaitingTests):
    def setUp(self):
        swap = patch.object(oracle,"WaitingPolicy",CertifiedWaiting)
        swap.start()
        self.addCleanup(swap.stop)


class SolverChecks(unittest.TestCase):
    def test_all_small_quotas(self):
        tested = 0
        for vector in product(range(4),repeat=5):
            rows = {i:dict(score=s,wait_steps=0) for i,s in enumerate(vector)}
            for k in range(1,len(rows)):
                ref = dict.fromkeys(sorted(rows,key=lambda p:-vector[p])[:k])
                limit = min(vector[p] for p in ref)
                score = sum(vector[p] for p in ref)
                for cap in (0,1):
                    def vectorize(counts):
                        return tuple(counts[i] for i in range(4))
                    partitions = quota_options(rows,ref,set(rows),limit,cap,{},6,dict.fromkeys(rows,0))
                    actual = {vectorize(q) for _,_,q,_ in partitions}
                    expected = {vectorize(Counter(vector[p] for p in chosen))
                                for chosen in combinations(rows,k)
                                if score-sum(vector[p] for p in chosen)<=cap}
                    self.assertEqual(actual,expected)
                    self.assertLessEqual(len(actual),3)
                    tested += 1
        print("grade partitions",tested)

    def test_physical_placement(self):
        counts = Counter()
        for rows,zones,prev,pressure,moves,plans,clinical,risk,high,union,cutoff in cases():
            for r in rows:
                r["remaining_est_steps"] = 3
            _,guard = generate_candidates(rows,zones,prev,len(prev),pressure,1000,0,variants=0)
            guard["raw_loss_score"] = 0
            tariffs = {g:200-2*pressure[g] for g in pressure}
            args = (rows,zones,prev,clinical[0],risk[0],len(prev),pressure,
                    list(range(13)),dict.fromkeys(prev,0),0,moves)
            for eps in (0,7,300):
                kwargs = dict(epsilon=eps,cutoff=cutoff,mode="placement",high_dest_pressure=tariffs)
                expected = brute(rows,zones,prev,plans,risk,high,union,tariffs,eps,
                                 "placement",0,0,0,0.)
                result = solve_final(guard,counts,*args,**kwargs)
                self.assertEqual(result["objective"],min(expected.values()))
                self.assertEqual(expected[tuple(sorted(result["assignment"].items()))],result["objective"])
                self.assertEqual(normalized(result),normalized(solve_proactive(*args,**kwargs)))
        print("placement checks",dict(counts))
        self.assertGreater(counts["ward_cycle"],50)
        self.assertGreater(counts["original_final"],50)

    def test_repeated_random_state(self):
        rng = Random(20261222)
        counters = Counter()
        for j in range(1200):
            n = rng.randrange(2,19)
            zones = dict(enumerate(rng.choices("ABC",k=n)))
            rows = [oracle.patient(str(i),rng.choice("ABCD"),rng.randrange(4),rng.randint(-3,4),
                                   rng.randrange(8),rng.randrange(4),rng.randrange(1,5))
                    for i in range(n+rng.randint(1,10))]
            rng.shuffle(rows)
            k = rng.randrange(n)
            prev = dict(zip([r["pid"] for r in rows[:k]],rng.sample(list(zones),k)))
            cap = j%2
            m = rng.randrange(n+1)
            policies = [c(GuardConfig(),{"A":100,"B":300},loss_limit=cap,loss_budget_bp=None)
                        for c in (WaitingPolicy,CertifiedWaiting)]
            expected,actual = [p(rows,zones,prev,m) for p in policies]
            self.assertEqual(expected,actual)
            self.assertEqual(policies[0].last_audit,policies[1].last_audit)
            counters[policies[1].last_stats["certificate"]] += 1
            ward = {p:zones[b] for p,b in actual.items()}
            self.assertEqual(lift(ward,zones,prev),_assign_beds(ward,zones,prev))
        print("paired waiting",dict(counters))
        for key in ("unique_flow","tie","network_bound","bounded","prefix"):
            self.assertGreater(counters[key],0)

    def test_cache_fixed_identities(self):
        counter = Counter()
        cache = DecisionCache(counter)
        zones = {0:"A",1:"A"}
        for i,(before,g) in enumerate(((0,"B"),(1,"B"),(0,"A"))):
            incumbent = "old"+str(i)
            prev = {incumbent:before}
            rows = {p:oracle.patient(p,z,1,c) for p,z,c in
                    ((incumbent,g,0),("X","A",2),("Y","A",-2))}
            ref = {**prev,"X":1-before}
            plan = cache.improve(rows,zones,prev,ref,{"X":2,"Y":-2},{"X","Y"},
                                 1,0,6,{},True,0,int(g!="A"),{})
            self.assertEqual(plan,{**prev,"Y":1-before})
        self.assertEqual(counter["solve_reuse"],1)
        cache.clear()
        self.assertFalse(cache.results)

    def test_cycles(self):
        self.assertTrue(no_negative_cycle({(0,1):3,(1,0):-3},[0,1]))
        self.assertFalse(no_negative_cycle({(0,1):3,(1,0):-4},[0,1]))
        # Partial capacity permits traversing the same edge in both directions.
        for duplicate in (False,True):
            net = min_cost_flow.SimpleMinCostFlow()
            net.add_arc_with_capacity_and_unit_cost(0,1,3,1)
            if duplicate:
                net.add_arc_with_capacity_and_unit_cost(0,1,3,1)
            net.set_node_supply(0,1)
            net.set_node_supply(1,-1)
            self.assertEqual(net.solve(),net.OPTIMAL)
            self.assertEqual(unique_allocation(net,{0}),not duplicate)


if __name__=="__main__":
    unittest.main(verbosity=2)

