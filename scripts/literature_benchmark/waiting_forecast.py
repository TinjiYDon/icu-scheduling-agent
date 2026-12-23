"""Historical survival forecasts and a visible-state rolling waiting-cost proxy."""
from __future__ import annotations

import bisect
import hashlib
import json
from pathlib import Path
from statistics import mean

from run_stability_benchmark import duration, group


ROOT = Path(__file__).resolve().parents[3]
COHORTS = tuple(ROOT / "output" / name / "clinical_cohort.json" for name in (
    "icu_stability_benchmark", "icu_pressure_confirmation", "icu_tie_optimization",
))
DEVELOPMENT = ROOT / "output/icu_tie_refinement/clinical_cohort.json"
HORIZONS = (1, 2, 3, 6, 9, 12, 18, 24, 36, 48)
GROUPS = ("0", "1-3", "4-6", "7+")
ZONES = ("CCU", "MICU", "SICU", "NICU")
SCORES = tuple(range(13))
STATIC_SHRINKAGE = 20
TREND_SHRINKAGE = 25
MAX_SPENT = 59


def survivors(sorted_durations, elapsed):
    return len(sorted_durations) - bisect.bisect_right(sorted_durations, elapsed)


def sign(current, initial):
    return (current > initial) - (current < initial)


def conditional_center(primary, fallback, spent):
    count = survivors(primary, spent)
    if count:
        return [survivors(primary, spent + h) / count for h in HORIZONS]
    count = survivors(fallback, spent)
    return ([survivors(fallback, spent + h) / count for h in HORIZONS] if count
            else [0.0 for _ in HORIZONS])


def shrink_curve(local, center, spent, strength):
    count = survivors(local, spent)
    return [(survivors(local, spent + h) + strength * probability) / (count + strength)
            for h, probability in zip(HORIZONS, center)]


def fit(profiles):
    """Return empirical survival curves with fixed score and trend shrinkage."""
    cases = [(p, duration(p)) for p in profiles]
    if not cases:
        raise ValueError("Training profiles are empty")
    global_durations = sorted(d for _, d in cases)
    grouped = {g: sorted(d for p, d in cases if group(p["scores"][0]) == g) for g in GROUPS}
    static, trend, old = {}, {}, {}
    for initial in SCORES:
        score = str(initial)
        center = grouped[group(initial)]
        centers = [conditional_center(center, global_durations, spent) for spent in range(MAX_SPENT + 1)]
        static[score], trend[score], old[score] = {}, {}, {}
        for zone in ZONES:
            local = [(p, d) for p, d in cases if p["scores"][0] == initial and p["zone"] == zone]
            local_durations = sorted(d for _, d in local)
            static_curve = shrink_curve(local_durations, centers[0], 0, STATIC_SHRINKAGE)
            static[score][zone] = static_curve
            trend[score][zone] = {}
            for elapsed in range(7):
                trend[score][zone][str(elapsed)] = {
                    str(direction): (static_curve if elapsed == 0 else shrink_curve(
                        sorted(d for p, d in local if sign(p["scores"][elapsed], initial) == direction),
                        static_curve, 0, TREND_SHRINKAGE))
                    for direction in (-1, 0, 1)
                }
            old[score][zone] = [shrink_curve(local_durations, center, spent, STATIC_SHRINKAGE)
                                for spent, center in enumerate(centers)]
    return {"horizons": list(HORIZONS), "static": static, "trend": trend, "old": old,
            "static_shrinkage": STATIC_SHRINKAGE, "trend_shrinkage": TREND_SHRINKAGE,
            "max_spent": MAX_SPENT, "survival": "P(ceil(residual_hours/2)>h), conditional on >spent for incumbents"}


def validation_metrics(forecast, profiles):
    """Prediction errors on development patients kept outside model fitting."""
    result = {"subjects": len(profiles), "horizons": list(HORIZONS), "new": {}, "old": {}}
    for elapsed in (0, 3, 6):
        errors = {name: [[] for _ in HORIZONS] for name in ("static", "trend")}
        occupancy_errors = {name: [] for name in errors}
        # Report the discrete survival approximation to 24h truncated occupancy.
        intervals = [right - left for left, right in zip((0,) + HORIZONS, HORIZONS)]
        for p in profiles:
            initial, zone = p["scores"][0], p["zone"]
            d = duration(p)
            curves = {
                "static": forecast["static"][str(initial)][zone],
                "trend": forecast["trend"][str(initial)][zone][str(elapsed)][str(sign(p["scores"][elapsed], initial))],
            }
            for name, curve in curves.items():
                for index, (h, probability) in enumerate(zip(HORIZONS, curve)):
                    errors[name][index].append(probability - (d > h))
                estimate = sum(width * probability for width, h, probability in zip(intervals, HORIZONS, curve) if h <= 12)
                occupancy_errors[name].append(abs(estimate - min(d, 12)))
        result["new"][str(elapsed)] = {
            name: {"brier": mean(error ** 2 for horizon_errors in values for error in horizon_errors),
                   "survival_mae": mean(abs(error) for horizon_errors in values for error in horizon_errors),
                   "truncated_24h_occupancy_mae_periods": mean(occupancy_errors[name]),
                   "brier_by_horizon": [mean(error ** 2 for error in horizon_errors) for horizon_errors in values]}
            for name, values in errors.items()
        }
    for spent in (0, 3, 12, 24, 48):
        errors = [[] for _ in HORIZONS]
        for p in profiles:
            d = duration(p)
            if d <= spent:
                continue
            curve = forecast["old"][str(p["scores"][0])][p["zone"]][spent]
            for index, (h, probability) in enumerate(zip(HORIZONS, curve)):
                errors[index].append(probability - (d > spent + h))
        result["old"][str(spent)] = {
            "surviving_subjects": len(errors[0]),
            "brier": mean(error ** 2 for horizon_errors in errors for error in horizon_errors),
            "survival_mae": mean(abs(error) for horizon_errors in errors for error in horizon_errors),
            "brier_by_horizon": [mean(error ** 2 for error in horizon_errors) for horizon_errors in errors],
        }
    return result


def build_forecast():
    """Fit on the first three clinical cohorts and record their file fingerprints."""
    training = []
    fingerprints = []
    for path in COHORTS:
        raw = path.read_bytes()
        cohort = json.loads(raw)
        metadata = cohort["metadata"]
        prior = metadata.get("prior_cohorts", [])
        if "prior_cohort" in metadata:
            prior = [metadata["prior_cohort"]]
        assert [row["sha256"] for row in prior] == [row["sha256"] for row in fingerprints]
        fingerprints.append({"path": path.relative_to(ROOT).as_posix(), "sha256": hashlib.sha256(raw).hexdigest(),
                             "subjects": len(cohort["profiles"])})
        training.extend(cohort["profiles"])
    assert [record["subjects"] for record in fingerprints] == [1068, 1264, 1323]
    assert len(training) == len({p["profile_id"] for p in training}) == 3655
    model = fit(training)
    model["training"] = {"cohorts": fingerprints, "subjects": len(training)}
    return model


def development_validation(forecast):
    """Explicit separate diagnostic on cohort four. Never inspect cohort five."""
    raw = DEVELOPMENT.read_bytes()
    cohort = json.loads(raw)
    assert len(cohort["profiles"]) == 1265
    prior = cohort["metadata"]["prior_cohorts"]
    assert [row["sha256"] for row in prior] == [row["sha256"] for row in forecast["training"]["cohorts"]]
    diagnostic = validation_metrics(forecast, cohort["profiles"])
    diagnostic["development_cohort_sha256"] = hashlib.sha256(raw).hexdigest()
    return diagnostic


def _intervals(horizon):
    """Right-endpoint integration on specified knots, interpolating a final partial interval."""
    intervals = []
    left = 0
    for index, right in enumerate(HORIZONS):
        endpoint = min(right, horizon)
        fraction = (endpoint - left) / (right - left)
        intervals.append((endpoint, endpoint - left, index, fraction))
        if endpoint == horizon:
            break
        left = right
    return intervals


def _interpolated(curve, index, fraction):
    left = 1.0 if index == 0 else curve[index - 1]
    return left + fraction * (curve[index] - left)


def apply_waiting_features(rows, previous, admitted, tick, forecast, *, beds, horizon, age_weight,
                           variant, arrival_rate=0.0):
    """Attach integer additive waiting costs from current visible state only.

    `beds` is total bed count. All rows carry initial_score. `previous` maps
    incumbents to beds; `admitted` maps those incumbents to admission ticks.
    `arrival_rate` is a nonnegative externally supplied recent arrivals/period.
    Expected release counts use the strict cutoff admissions with fractional
    inclusion of tied candidates. The same weights are used for every row.
    """
    if variant not in ("static", "trend", "fifo"):
        raise ValueError("Unsupported waiting variant")
    if not 1 <= horizon <= HORIZONS[-1] or age_weight < 0 or arrival_rate < 0 or beds < len(previous):
        raise ValueError("Invalid waiting forecast parameters")
    for row in rows:
        row["waiting_cost"] = 0
    waiting = [row for row in rows if row["pid"] not in previous]
    k = min(len(waiting), beds - len(previous))
    queue = len(waiting) - k
    diagnostic = {"k": k, "queue": queue, "horizons": [], "weights": [], "expected_releases": []}
    if not k or not queue:
        return diagnostic
    def age_cost(row):
        return age_weight * min(row["wait_steps"], 24) * (1 + .1 * row["score"])
    if variant == "fifo":
        for row in waiting:
            row["waiting_cost"] = -round(100 * age_cost(row))
        return diagnostic

    intervals = _intervals(horizon)
    curves = {}
    for row in rows:
        pid, initial, zone = row["pid"], row["initial_score"], row["zone"]
        if pid in previous:
            spent = min(MAX_SPENT, tick - admitted[pid])
            assert spent >= 0
            curve = forecast["old"][str(initial)][zone][spent]
        elif variant == "trend":
            elapsed = min(6, row["wait_steps"])
            curve = forecast["trend"][str(initial)][zone][str(elapsed)][str(sign(row["score"], initial))]
        else:
            curve = forecast["static"][str(initial)][zone]
        curves[pid] = [_interpolated(curve, index, fraction) for _, _, index, fraction in intervals]

    cutoff = sorted((row["W"] for row in waiting), reverse=True)[k - 1]
    mandatory = sum(row["W"] > cutoff for row in waiting)
    tied = sum(row["W"] == cutoff for row in waiting)
    tie_probability = (k - mandatory) / tied
    expected_releases = [0.0 for _ in intervals]
    for row in rows:
        pid = row["pid"]
        probability = (1.0 if pid in previous or row["W"] > cutoff else
                       tie_probability if row["W"] == cutoff else 0.0)
        for index, survival in enumerate(curves[pid]):
            expected_releases[index] += probability * (1.0 - survival)
    weights = []
    for (endpoint, _, _, _), releases in zip(intervals, expected_releases):
        demand = queue + arrival_rate * endpoint
        weights.append(max(0.0, min(1.0, (demand - releases) / max(1.0, demand))))
    for row in waiting:
        occupancy = sum(width * weight * survival for (_, width, _, _), weight, survival
                        in zip(intervals, weights, curves[row["pid"]]))
        row["waiting_cost"] = round(100 * (occupancy - age_cost(row)))
    diagnostic.update(horizons=[interval[0] for interval in intervals], weights=weights,
                      expected_releases=expected_releases)
    return diagnostic


if __name__ == "__main__":
    print(json.dumps(development_validation(build_forecast()), indent=2))
