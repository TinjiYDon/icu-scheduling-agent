"""Focused regression tests for the LOS CDF and quantile transport."""
import unittest

import numpy as np

from clinical_los_policy import conditional_duration, conditional_release, clinical_paths, clinical_admission_cost
from multistage_forecast_v2 import load_training_forecast_v2, sample_paths
from multistage_admission_refinement import apply_admission_cost


class ClinicalPolicyTests(unittest.TestCase):
    def test_condition_and_inverse(self):
        knots = [0, 1, 3, 8]
        curve = [0., .1, .5, 1.]
        u = (np.arange(10000)+.5)/10000
        for spent in (0,1,2,4,7):
            values = conditional_duration(knots, curve, spent, u)
            self.assertTrue(np.all(values>spent))
            self.assertTrue(np.all(values<=knots[-1]))
            for h,p in enumerate(conditional_release(knots,curve,spent,np.arange(9))):
                self.assertAlmostEqual(float(np.mean(values<=spent+h)),p,delta=1/len(u))

    def test_quantile_transport_preserves_other_future_draws(self):
        model=load_training_forecast_v2()
        knots=[0,1,3,8,100]
        rows=[dict(pid="A",rank=1,zone="MICU",arrival=0,scores_seen=[2,2,3],initial_score=2,score=3,
                   estimated_los_steps=5,clinical_cdf=[0,.1,.6,.9,1.]),
              dict(pid="B",rank=2,zone="SICU",arrival=1,scores_seen=[1,1],initial_score=1,score=1,
                   estimated_los_steps=8,clinical_cdf=[0,0,0,.1,1.])]
        prev={"A":1};admitted={"A":0};arrivals=[0,1,0]
        original=sample_paths(rows,prev,admitted,2,arrivals,3,6,71,model,beds=40)
        revised=clinical_paths(rows,prev,admitted,2,arrivals,3,6,71,model,knots,"clinical",beds=40)
        for old,new in zip(original,revised):
            self.assertEqual(set(old["patients"]),set(new["patients"]))
            self.assertGreater(new["patients"]["A"]["service_steps"],2)
            for p in old["patients"]:
                if p in {"A","B"}:
                    self.assertEqual({k:v for k,v in old["patients"][p].items() if k!="service_steps"},
                                     {k:v for k,v in new["patients"][p].items() if k!="service_steps"})
                else:
                    self.assertEqual(old["patients"][p],new["patients"][p])
        extra=[dict(r,profile_id="forbidden",residual_hours=9999) for r in rows]
        self.assertEqual(revised,clinical_paths(extra,prev,admitted,2,arrivals,3,6,71,model,knots,"clinical",beds=40))

    def test_v2_congestion_cost_matches_existing_policy(self):
        model=load_training_forecast_v2()
        rows=[dict(pid=f"P{i}",rank=i,zone="MICU",arrival=0,score=i%3,initial_score=i%3,
                   scores_seen=[i%3]*4,W=1000+100*(i%3),wait_steps=3) for i in range(1,8)]
        zones={1:"MICU",2:"MICU",3:"SICU"};prev={"P1":1};admitted={"P1":0};arrivals=[6,0,0,0]
        old=[dict(r) for r in rows];new=[dict(r) for r in rows]
        apply_admission_cost(old,zones,prev,admitted,3,arrivals,model,horizon=24,age_weight=.10)
        clinical_admission_cost(new,zones,prev,admitted,3,arrivals,model,[],mode="v2",horizon=24,age_weight=.10)
        self.assertEqual([r["waiting_cost"] for r in old],[r["waiting_cost"] for r in new])


if __name__ == "__main__":
    unittest.main()
