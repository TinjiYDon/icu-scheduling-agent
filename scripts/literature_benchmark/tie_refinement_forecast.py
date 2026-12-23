"""Historical short-horizon forecasts for tie refinement, apart from frozen H."""
from __future__ import annotations

import hashlib
import json
from math import sqrt
from pathlib import Path
from statistics import mean

from run_stability_benchmark import duration, group


ROOT = Path(__file__).resolve().parents[3]
STABILITY = ROOT / "output/icu_stability_benchmark"
PRESSURE = ROOT / "output/icu_pressure_confirmation"
GROUPS = ("0", "1-3", "4-6", "7+")
ZONES = ("CCU", "MICU", "SICU", "NICU")
HORIZON = 12
STATIC_SHRINKAGE = 20
TREND_SHRINKAGE = 25


def direction(profile, elapsed):
    """Sign of the score change visible at the specified decision period."""
    scores = profile["scores"]
    current = scores[min(6, max(0, elapsed))]
    initial = scores[0]
    return (current > initial) - (current < initial)


def fit(profiles):
    """Fit only on explicitly supplied historical clinical profiles."""
    cases = [(p, duration(p)) for p in profiles]
    grouped = {g: [(p, d) for p, d in cases if group(p["scores"][0]) == g]
               for g in GROUPS}
    static, trend, horizon, release, release_probability = {}, {}, {}, {}, {}
    for g, population in grouped.items():
        center_cases = population or cases
        center = mean(min(HORIZON, d) for _, d in center_cases)
        release_center = mean(d <= HORIZON for _, d in center_cases)
        static[g], trend[g], horizon[g], release[g], release_probability[g] = {}, {}, {}, {}, {}
        conditional_centers = []
        for spent in range(60):
            remaining = [min(HORIZON, d - spent) for _, d in population if d > spent]
            if not remaining:
                remaining = [min(HORIZON, d - spent) for _, d in cases if d > spent]
            conditional_centers.append(mean(remaining) if remaining else 1)
        for zone in ZONES:
            local = [(p, d) for p, d in population if p["zone"] == zone]
            static_value = (sum(min(HORIZON, d) for _, d in local) + STATIC_SHRINKAGE * center) / (
                len(local) + STATIC_SHRINKAGE
            )
            static[g][zone] = round(10 * static_value)
            trend[g][zone] = {}
            for elapsed in range(7):
                by_direction = {}
                for sign in (-1, 0, 1):
                    subset = [min(HORIZON, d) for p, d in local if direction(p, elapsed) == sign]
                    if elapsed == 0:
                        # At arrival the direction is always zero and no extra evidence exists.
                        value = static_value
                    else:
                        value = (sum(subset) + TREND_SHRINKAGE * static_value) / (len(subset) + TREND_SHRINKAGE)
                    by_direction[str(sign)] = round(10 * value)
                trend[g][zone][str(elapsed)] = by_direction

            horizon[g][zone] = []
            for spent, conditional_center in enumerate(conditional_centers):
                remaining = [min(HORIZON, d - spent) for _, d in local if d > spent]
                value = (sum(remaining) + STATIC_SHRINKAGE * conditional_center) / (
                    len(remaining) + STATIC_SHRINKAGE
                )
                horizon[g][zone].append(max(1, round(value)))

            probability = (sum(d <= HORIZON for _, d in local) + STATIC_SHRINKAGE * release_center) / (
                len(local) + STATIC_SHRINKAGE
            )
            release_probability[g][zone] = probability
            release[g][zone] = 10 - min(10, round(20 * probability))
    return dict(static=static, trend=trend, horizon=horizon, release=release,
                release_probability=release_probability)


def historical_baselines(dev, old_h):
    """Reconstruct coarse predictions from the original 356-member dev split."""
    truncation = {g: [min(HORIZON, duration(p)) for p in dev if group(p["scores"][0]) == g]
                  for g in GROUPS}
    global_mean = mean(min(HORIZON, duration(p)) for p in dev)
    coarse = {g: mean(values) if values else global_mean for g, values in truncation.items()}
    old_zone = {}
    for g in GROUPS:
        old_zone[g] = {}
        values = truncation[g]
        # Same score-level fallback and 10-case shrinkage as the first tie-stage prediction.
        center = mean(values) if len(values) >= 10 else global_mean
        for zone in ZONES:
            local = [min(HORIZON, duration(p)) for p in dev
                     if group(p["scores"][0]) == g and p["zone"] == zone]
            old_zone[g][zone] = round(10 * (sum(local) + 10 * center) / (len(local) + 10)) / 10
    return coarse, {g: min(HORIZON, old_h[g][0]) for g in GROUPS}, old_zone


def compare_validation(first, second, old_dev, old_h):
    """Predict the second cohort using models trained solely on the first cohort."""
    model = fit(first)
    coarse, clipped_h, old_zone = historical_baselines(old_dev, old_h)
    by_elapsed = {}
    for elapsed in (0, 3, 6):
        errors = {name: [] for name in ("prior356_coarse", "prior356_clipped_H", "prior356_zone",
                                        "static", "trend")}
        for p in second:
            g, zone = group(p["scores"][0]), p["zone"]
            truth = min(HORIZON, duration(p))
            predictions = {
                "prior356_coarse": coarse[g],
                "prior356_clipped_H": clipped_h[g],
                "prior356_zone": old_zone[g][zone],
                "static": model["static"][g][zone] / 10,
                "trend": model["trend"][g][zone][str(elapsed)][str(direction(p, elapsed))] / 10,
            }
            for name, prediction in predictions.items():
                errors[name].append(prediction - truth)
        by_elapsed[str(elapsed)] = {
            name: {"rmse": sqrt(mean(error ** 2 for error in residuals)),
                   "mae": mean(abs(error) for error in residuals)}
            for name, residuals in errors.items()
        }
    return {"train_subjects": len(first), "validation_subjects": len(second),
            "original_development_subjects": len(old_dev), "unit": "two-hour decision periods",
            "target": "min(12, ceil(residual_hours/2))", "by_elapsed": by_elapsed}


def build_forecast():
    """Fit the frozen tables on the first and second historical cohorts only."""
    first_bytes = (STABILITY / "clinical_cohort.json").read_bytes()
    second_bytes = (PRESSURE / "clinical_cohort.json").read_bytes()
    old_design = json.loads((STABILITY / "protocol.json").read_bytes())
    first = json.loads(first_bytes)
    second = json.loads(second_bytes)
    first_hash = hashlib.sha256(first_bytes).hexdigest()
    second_hash = hashlib.sha256(second_bytes).hexdigest()
    assert first_hash == old_design["cohort_sha256"]
    assert first_hash == second["metadata"]["prior_cohort"]["sha256"]
    assert second["metadata"]["prior_cohort"]["candidate_subject_overlap_count"] == 0
    first_profiles, second_profiles = first["profiles"], second["profiles"]
    assert len(first_profiles) == 1068 and len(second_profiles) == 1264
    old_dev_ids = set(old_design["dev_ids"])
    old_dev = [p for p in first_profiles if p["profile_id"] in old_dev_ids]
    assert len(old_dev) == len(old_dev_ids) == 356
    profiles = first_profiles + second_profiles
    assert len({p["profile_id"] for p in profiles}) == len(profiles)
    validation = compare_validation(first_profiles, second_profiles, old_dev, old_design["forecast"])
    result = fit(profiles)
    result["validation"] = validation
    result["training"] = {
        "first_cohort_sha256": first_hash,
        "second_cohort_sha256": second_hash,
        "first_cohort_subjects": len(first_profiles),
        "second_cohort_subjects": len(second_profiles),
        "total_subjects": len(profiles),
        "static_shrinkage": STATIC_SHRINKAGE,
        "trend_shrinkage": TREND_SHRINKAGE,
        "horizon_steps": HORIZON,
        "static_and_trend_unit": "tenths of a two-hour period",
        "conditional_horizon_unit": "two-hour periods",
        "trend_input": "sign(score at min(6, elapsed periods) minus initial score)",
        "release_cost_definition": "10 - min(10, round(20 * estimated departure probability within 24h))",
    }
    return result


if __name__ == "__main__":
    print(json.dumps(build_forecast()["validation"], indent=2))
