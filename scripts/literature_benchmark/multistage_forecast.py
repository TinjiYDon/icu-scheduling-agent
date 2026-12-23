"""Conditional, training-only joint LOS/score sampling for multistage decisions.

The historical profiles mix real three-component score records with a synthetic
request-time axis; LOS is resampled as service duration (starting at admission).
These draws are model scenarios, not observed future outcomes.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
COHORTS = tuple(ROOT / "output" / name / "clinical_cohort.json" for name in (
    "icu_stability_benchmark", "icu_pressure_confirmation", "icu_tie_optimization", "icu_tie_refinement",
))
DEVELOPMENT = ROOT / "output/icu_waiting_optimization/clinical_cohort.json"
EXPECTED_TRAINING = (1068, 1264, 1323, 1265)
ZONES = ("CCU", "MICU", "SICU", "NICU")
SCORE_STEPS = 7
CACHE_LIMIT = 512
RATE_WINDOW = 6
PRIOR_PERIODS = 2.0
# Prior derives from earlier scenario design, not the current test's true load.
OLD_SCENARIO_LOAD_MEAN = (0.75 + 1.05 + 1.40 + 2.40) / 4


def _duration(profile):
    return max(1, int(np.ceil(profile["residual_hours"] / 2)))


def _group(score):
    return 0 if score == 0 else 1 if score <= 3 else 2 if score <= 6 else 3


class Forecast:
    def __init__(self, profiles):
        self.scores = np.asarray([p["scores"] for p in profiles], dtype=np.int16)
        self.durations = np.asarray([_duration(p) for p in profiles], dtype=np.int32)
        self.zones = np.asarray([p["zone"] for p in profiles])
        if not len(profiles) or self.scores.shape != (len(profiles), SCORE_STEPS):
            raise ValueError("Training requires nonempty complete seven-snapshot profiles")
        if np.any(self.scores < 0) or np.any(self.scores > 12) or not set(self.zones) <= set(ZONES):
            raise ValueError("Invalid training profile score or zone")
        self.mean_duration = float(self.durations.mean())
        groups = np.asarray([_group(p["scores"][0]) for p in profiles])
        self.estimates = [max(1, round(float(self.durations[groups == g].mean())))
                          if np.any(groups == g) else max(1, round(self.mean_duration))
                          for g in range(4)]
        self.training = {"subjects": len(profiles)}
        self.cache = OrderedDict()

    def conditional_cdf(self, zone, history, spent):
        """Empirical joint donors conditioned on visible history and survival.

        A smooth score-history distance uses the initial and most recent scores
        with extra weight, a mean prefix error, and preference-zone agreement.
        Five percent global-survivor weight regularizes rare score histories.
        """
        key = (zone, tuple(history), spent)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        if zone not in ZONES or not 1 <= len(history) <= SCORE_STEPS or spent < 0:
            raise ValueError("Invalid observed patient history")
        elapsed = len(history) - 1
        err = np.abs(self.scores[:, :elapsed + 1] - np.asarray(history, dtype=np.int16))
        # Current score and request score dominate older transient deviations.
        distance = .55 * err[:, 0] + .75 * err[:, -1] + .45 * err.mean(axis=1)
        eligible = self.durations > spent
        # If a service age exceeds all training durations, the extrapolation
        # retains score donors and imposes the minimum feasible residual below.
        if not np.any(eligible):
            eligible = np.ones(len(self.durations), dtype=bool)
        weights = np.exp(-distance) * np.where(self.zones == zone, 1.0, .25) * eligible
        weights /= weights.sum()
        probabilities = .95 * weights + .05 * eligible / eligible.sum()
        cdf = np.cumsum(probabilities)
        np.minimum(cdf, 1.0, out=cdf)
        cdf[-1] = 1.0
        self.cache[key] = cdf
        if len(self.cache) > CACHE_LIMIT:
            self.cache.popitem(last=False)
        return cdf

    def conditional_draws(self, zone, history, spent, rng, count):
        cdf = self.conditional_cdf(zone, history, spent)
        return np.searchsorted(cdf, rng.random(count), side="right")

    def continue_scores(self, history, donor):
        """Preserve all observed scores, then transplant donor score increments."""
        elapsed = len(history) - 1
        differences = self.scores[donor, elapsed + 1:] - self.scores[donor, elapsed]
        future = np.clip(history[-1] + differences, 0, 12).tolist()
        return list(history) + future


def fit_forecast(profiles):
    return Forecast(list(profiles))


def load_training_forecast():
    """Fit only the first four cohorts; authenticate their historical chain."""
    profiles, fingerprints = [], []
    for path in COHORTS:
        raw = path.read_bytes()
        cohort = json.loads(raw)
        meta = cohort["metadata"]
        prior = meta.get("prior_cohorts", [])
        if "prior_cohort" in meta:
            prior = [meta["prior_cohort"]]
        if [row["sha256"] for row in prior] != [row["sha256"] for row in fingerprints]:
            raise ValueError("Historical training cohort chain disagrees")
        fingerprints.append({
            "path": path.relative_to(ROOT).as_posix(), "sha256": hashlib.sha256(raw).hexdigest(),
            "subjects": len(cohort["profiles"]),
        })
        profiles.extend(cohort["profiles"])
    if tuple(r["subjects"] for r in fingerprints) != EXPECTED_TRAINING:
        raise ValueError("Historical training cohort sizes changed")
    if len(profiles) != len({p["profile_id"] for p in profiles}):
        raise ValueError("Duplicate historical profile IDs")
    model = fit_forecast(profiles)
    model.training = {"cohorts": fingerprints, "subjects": len(profiles),
                      "mean_service_steps": model.mean_duration}
    return model


def sample_paths(rows, previous, admitted, tick, arrivals_history, H, S, seed, model, *, beds=None):
    """Draw S common rollout worlds from the observed root state alone.

    The caller provides the exact chronological visible score prefix, through
    min(6, tick-arrival). It also supplies the already observed arrival counts
    through tick. Future service and score changes come only from historical
    donors. Future arrivals follow the Gamma-Poisson posterior given at most
    six recent counts and a two-period old-design prior.
    """
    if H < 1 or S < 1 or tick < 0:
        raise ValueError("Positive rollout size and horizon required")
    if not set(previous) <= set(admitted):
        raise ValueError("Missing admission times for surviving incumbents")
    if len(arrivals_history) != tick + 1 or any(n < 0 for n in arrivals_history):
        raise ValueError("Supply nonnegative arrival history through the root tick")
    if beds is None:
        beds = max(60, len(previous))
    if beds < len(previous):
        raise ValueError("Invalid bed count")

    rng = np.random.default_rng(seed)
    rows = sorted(rows, key=lambda row: (row["rank"], row["pid"]))
    paths = [
        {"patients": {}, "initial": dict(previous), "root_tick": tick,
         "horizon": tick + H + 1, "admitted": {pid: admitted[pid] for pid in previous},
         "step_hours": 2}
        for _ in range(S)
    ]
    observed_ids = {r["pid"] for r in rows}
    observed_ranks = {r["rank"] for r in rows}
    if len(observed_ids) != len(rows) or len(observed_ranks) != len(rows) or not set(previous) <= observed_ids:
        raise ValueError("Invalid root patient IDs or ranks")

    for row in rows:
        pid = row["pid"]
        arrival = row["arrival"]
        history = list(row["scores_seen"])
        if (arrival > tick or len(history) != min(SCORE_STEPS, tick - arrival + 1)
                or not history or history[0] != row["initial_score"] or history[-1] != row["score"]
                or not all(0 <= s <= 12 for s in history)):
            raise ValueError(f"Inconsistent visible score history for {pid}")
        incumbent = pid in previous
        spent = tick - admitted[pid] if incumbent else 0
        if spent < 0:
            raise ValueError("Admission follows root tick")
        draws = model.conditional_draws(row["zone"], history, spent, rng, S)
        for path, donor in zip(paths, draws):
            path["patients"][pid] = {
                "pid": pid, "rank": row["rank"], "zone": row["zone"],
                "scores": model.continue_scores(history, donor),
                "arrival": arrival, "estimate": row["estimated_los_steps"],
                "service_steps": max(spent + 1, int(model.durations[donor])),
                "incumbent": incumbent,
            }

    recent = arrivals_history[-RATE_WINDOW:]
    prior_rate = OLD_SCENARIO_LOAD_MEAN * beds / model.mean_duration
    posterior_shape = PRIOR_PERIODS * prior_rate + sum(recent)
    posterior_rate = PRIOR_PERIODS + len(recent)
    estimated_population = max(max(observed_ranks, default=0),
                               round(beds / 2 + 60 * posterior_shape / posterior_rate))
    # Draw one arrival intensity for each path. Conditional Poisson increments
    # are independent given this rate, so uncertainty is coherent over time.
    arrival_rates = rng.gamma(posterior_shape, 1.0 / posterior_rate, size=S)
    for path, rate in zip(paths, arrival_rates):
        counts = rng.poisson(rate, size=H)
        total = int(counts.sum())
        donors = rng.integers(0, len(model.durations), size=total)
        rank_max = max(estimated_population, len(observed_ranks) + total)
        ranks = rng.choice([n for n in range(1, rank_max + 1) if n not in observed_ranks],
                           size=total, replace=False)
        number = 0
        for ahead, count in enumerate(counts, 1):
            for _ in range(int(count)):
                donor = donors[number]
                scores = model.scores[donor].tolist()
                # IDs are local to the rollout world; collision-check against
                # root IDs without needing any unavailable real future IDs.
                pid = f"F{tick + ahead:04d}_{number:05d}"
                while pid in observed_ids or pid in path["patients"]:
                    pid = "_" + pid
                path["patients"][pid] = {
                    "pid": pid, "rank": int(ranks[number]), "zone": str(model.zones[donor]),
                    "scores": scores, "arrival": tick + ahead, "estimate": model.estimates[_group(scores[0])],
                    "service_steps": int(model.durations[donor]), "incumbent": False,
                }
                number += 1
    return paths


def development_validation(model):
    """Holdout fifth-cohort forecast diagnostics, without modifying fit."""
    raw = DEVELOPMENT.read_bytes()
    cohort = json.loads(raw)
    prior = cohort["metadata"]["prior_cohorts"]
    if [row["sha256"] for row in prior] != [row["sha256"] for row in model.training["cohorts"]]:
        raise ValueError("Development cohort is not the next held-out cohort")
    profiles = cohort["profiles"]
    horizons = (1, 3, 6, 12, 24)
    result = {"development_cohort_sha256": hashlib.sha256(raw).hexdigest(),
              "subjects": len(profiles), "survival_horizons_steps": list(horizons),
              "applicant": {}, "incumbent": {}}
    for elapsed in (0, 3, 6):
        briers, score_errors, mean_score_errors, persistence_errors = [], [], [], []
        for p in profiles:
            history = p["scores"][:elapsed + 1]
            cdf = model.conditional_cdf(p["zone"], history, 0)
            probabilities = np.diff(cdf, prepend=0.0)
            duration = _duration(p)
            survival = [float(probabilities[model.durations > h].sum()) for h in horizons]
            briers.append([(prediction - (duration > h)) ** 2 for prediction, h in zip(survival, horizons)])
            if elapsed < 6:
                donor_future = np.clip(history[-1] + model.scores[:, elapsed + 1:] -
                                       model.scores[:, elapsed:elapsed + 1], 0, 12)
                true_future = np.asarray(p["scores"][elapsed + 1:])
                # Mean absolute score error across posterior predictive draws.
                score_errors.append(float((probabilities[:, None] * abs(donor_future - true_future)).sum(axis=0).mean()))
                predictive_mean = (probabilities[:, None] * donor_future).sum(axis=0)
                mean_score_errors.append(float(abs(predictive_mean - true_future).mean()))
                persistence_errors.append(float(abs(history[-1] - true_future).mean()))
        result["applicant"][str(elapsed)] = {
            "brier_by_horizon": np.mean(briers, axis=0).tolist(),
            "predictive_draw_score_mae": float(np.mean(score_errors)) if score_errors else None,
            "predictive_mean_score_mae": float(np.mean(mean_score_errors)) if mean_score_errors else None,
            "persistence_score_mae": float(np.mean(persistence_errors)) if persistence_errors else None,
        }
    for spent in (3, 12, 24, 48):
        errors = []
        for p in profiles:
            duration = _duration(p)
            if duration <= spent:
                continue
            cdf = model.conditional_cdf(p["zone"], p["scores"][:min(6, spent) + 1], spent)
            probs = np.diff(cdf, prepend=0.0)
            survival = [float(probs[model.durations > spent + h].sum()) for h in horizons]
            errors.append([(prediction - (duration > spent + h)) ** 2
                           for prediction, h in zip(survival, horizons)])
        result["incumbent"][str(spent)] = {
            "surviving_subjects": len(errors), "brier_by_horizon": np.mean(errors, axis=0).tolist(),
        }
    return result


if __name__ == "__main__":
    model = load_training_forecast()
    print(json.dumps({"training": model.training, "development_diagnostics": development_validation(model)}, indent=2))
