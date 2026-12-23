"""Independent numerical, information-set and sampling checks for forecast V2."""
import math
import unittest

import numpy as np

import multistage_forecast as old
import multistage_forecast_v2 as f


class ForecastV2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = f.load_training_forecast_v2()

    def test_arrival_mean_against_direct_bayes(self):
        self.assertEqual(self.model.training["subjects"], 4920)
        self.assertEqual(self.model.design_mean, 46.29213483146067)
        for beds in (40, 80):
            for tick in (0, 13, 14, 15, 39, 58):
                history = [1] * (tick+1)
                for horizon in (1, 3, 5, 12):
                    p = [.70/60 + .30/15 * (k < 15) for k in range(60)]
                    q, r = sum(p[:tick+1]), sum(p[tick+1:tick+1+horizon])
                    denominator = numerator = 0.
                    for load in (.75, 1.05, 1.4, 2.4):
                        n = round(load*beds*60/self.model.design_mean)
                        m = sum(history)
                        if m <= n:
                            likelihood = math.comb(n, m) * q**m * (1-q)**(n-m)
                            denominator += likelihood
                            numerator += likelihood * (n-m) * r / (1-q)
                    self.assertAlmostEqual(f.arrival_mean(history, beds, horizon, self.model),
                                           numerator/denominator, places=10)

    def test_survival_conditioning_is_direct_weighted_ratio(self):
        model = self.model
        for hist in [[0], [1, 2, 2, 3], [8]*7]:
            weights = np.where(model.zones == "SICU", 1., .03) * np.exp(
                -.5 * (abs(model.scores[:, 0]-hist[0]) + abs(model.scores[:, len(hist)-1]-hist[-1])))
            for spent in (0, 3, 12, 24, 48):
                mask = model.durations > spent
                for h in (0, 1, 3, 6, 12):
                    truth = weights[mask & (model.durations <= spent+h)].sum() / weights[mask].sum()
                    self.assertAlmostEqual(model.release_probability("SICU", hist, spent, h), truth)
                    donors = model.conditional_draws("SICU", hist, spent, np.random.default_rng(11), 8)
                    self.assertTrue(np.all(model.durations[donors] > spent))
                    estimate = np.mean(model.durations[donors] <= spent+h)
                    self.assertLessEqual(abs(estimate-truth), 1/8 + 1e-12)

    def test_order_prefix_future_and_service_clock(self):
        rows = [dict(pid="a", arrival=0, scores_seen=[1, 1, 2, 2, 3, 4, 4], score=4,
                     initial_score=1, rank=2, zone="MICU", estimated_los_steps=12),
                dict(pid="b", arrival=46, scores_seen=[2, 1, 2], initial_score=2, score=2,
                     rank=1, zone="CCU", estimated_los_steps=15)]
        def draw(root, mode="stratified"):
            return f.sample_paths(root, {"b": 1}, {"b": 47}, 48, [1]*49, 15, 64, 5,
                                  self.model, beds=40, mode=mode)
        paths = draw(rows)
        self.assertEqual(paths, draw([dict(r, scores=[12]*7, service_steps=1)
                                      for r in reversed(rows)]))
        self.assertTrue(any(p["patients"]["a"]["service_steps"] <= 48 for p in paths))
        for path in paths:
            patients = path["patients"]
            self.assertEqual(path["admitted"], {"b": 47})
            self.assertGreater(patients["b"]["service_steps"], 1)
            self.assertEqual(len({p["rank"] for p in patients.values()}), len(patients))
            for r in rows:
                self.assertEqual(patients[r["pid"]]["scores"][:len(r["scores_seen"])], r["scores_seen"])
            for pid, p in patients.items():
                if pid not in ("a", "b"):
                    self.assertTrue(48 < p["arrival"] < 60)
        with self.assertRaises(ValueError):
            draw([rows[0], dict(rows[1], scores_seen=[2, 2])])
        self.assertEqual(draw(rows, "legacy"),
                         old.sample_paths(rows, {"b": 1}, {"b": 47}, 48, [1]*49, 15, 64, 5,
                                          self.model._legacy, beds=40))

    def test_arrival_draws_match_posterior(self):
        seen = [3]*14
        paths = f.sample_paths([], {}, {}, 13, seen, 3, 4096, 345, self.model, beds=40)
        counts = np.array([len(p["patients"]) for p in paths])
        self.assertLess(abs(counts.mean()-f.arrival_mean(seen, 40, 3, self.model)),
                        5*counts.std()/np.sqrt(len(paths)))
        self.assertEqual(f.arrival_mean([1]*60, 40, 3, self.model), 0.)


if __name__ == "__main__":
    unittest.main()
