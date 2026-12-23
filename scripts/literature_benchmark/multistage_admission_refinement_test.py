"""Unit and development trajectory checks. No held-out cohort is loaded."""
import json
import unittest
from unittest.mock import patch

from evaluation import simulate
from multistage_admission_refinement import apply_admission_cost
from multistage_forecast_v2 import load_training_forecast_v2
from multistage_forecast import ROOT
from multistage_policy import visible_features
from multistage_policy_v2 import waiting_policy
from run_stability_benchmark import HIGH, make_scenario, prepare, pressure_for


class ToyForecast:
    def release_probability(self, zone, history, spent, horizon):
        # One incumbent admitted one tick after arrival, two tied applicants.
        if zone == "CCU":
            assert spent == 1
            return .5
        assert spent == 0
        return .5 if zone == "SICU" else 0.


class AdmissionTests(unittest.TestCase):
    @patch("multistage_admission_refinement.arrival_mean", return_value=.5)
    def test_cutoff_tie_and_truncation(self, _):
        rows = [dict(pid=z, W=1000, zone=z, arrival=56, initial_score=0, score=0,
                     scores_seen=[0]*3, wait_steps=2) for z in ("CCU", "SICU", "MICU")]
        forecast = ToyForecast()
        def run():
            return apply_admission_cost(rows, {1: "CCU", 2: "MICU"}, {"CCU": 1},
                                        {"CCU": 57}, 58, [0]*59, forecast)
        expected = run()
        self.assertEqual(expected["horizons"], [1])
        self.assertEqual(expected["expected_releases"], [.75])
        self.assertEqual(expected["weights"], [.5])
        self.assertEqual([r["waiting_cost"] for r in rows], [0, 5, 30])
        for r in rows:
            r.update(service_steps=500, scores=[12]*7)
        rows.reverse()
        self.assertEqual(run(), expected)
        self.assertEqual([r["waiting_cost"] for r in rows], [30, 5, 0])
        with self.assertRaises(ValueError):
            apply_admission_cost(rows, {1:"CCU"}, {}, {}, 58, [0]*60, forecast)

    def test_complete_development_trajectory(self):
        sixth = ROOT/"output/icu_multistage_research/clinical_cohort.json"
        pool = json.loads(sixth.read_bytes())["profiles"]
        _, _, design = prepare()
        forecast = load_training_forecast_v2()
        s = make_scenario(pool, design, seed=220101, beds=40, level="surge")
        policy = waiting_policy(pressure_for(s, design), 0, 0, 0, 0)
        admitted = dict.fromkeys(s["initial"], 0)
        arrivals, audits = [], []
        def decide(rows, zones, prev, M):
            tick = len(arrivals)
            visible_features(rows, s["patients"], design, admitted, prev, tick)
            arrivals.append(sum(r["arrival"] == tick and r["pid"] not in prev for r in rows))
            apply_admission_cost(rows, zones, prev, admitted, tick, arrivals, forecast)
            plan = policy(rows, zones, prev, M)
            admitted.update(dict.fromkeys(set(plan)-set(prev), tick))
            audits.append(policy.last_audit)
            return plan
        result = simulate(s, decide, s["move_budget"], HIGH)
        self.assertEqual(result["metrics"]["fallback_count"], 0)
        self.assertEqual(len(audits), 60)
        for a in audits:
            self.assertEqual(a["severe_ref"], a["severe_selected"])
            self.assertTrue(a["age_guard_ok"] and a["age_guard_steps"] == 6)
            self.assertLessEqual(a["moves"], a["ref_moves"])
            self.assertLessEqual(a["mismatch"], a["ref_mismatch"])
            self.assertLessEqual(a["raw_loss_score"], 1)
            self.assertLessEqual(4*a["total_score_loss"], a["total_low_admitted"])


if __name__ == "__main__":
    unittest.main()
