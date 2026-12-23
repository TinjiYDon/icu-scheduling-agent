"""Development revision of the four-cohort multistage forecasting model.

Arrival probabilities describe the published *simulation design* only. The
caller supplies chronological counts, never the realized load or total. The
clinical donor law uses no development or confirmation patients at fit time.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from math import exp, lgamma, log1p

import numpy as np

import multistage_forecast as old

PERIODS = 60
BURST = 15
LOADS = (.75, 1.05, 1.40, 2.40)
OTHER_ZONE = .03


def _exposure(t):
    """Prior probability that one request has arrived by the end of tick t."""
    n = min(PERIODS, t + 1)
    return .30 * min(n, BURST) / BURST + .70 * n / PERIODS


@lru_cache(maxsize=8192)
def _arrival_law(beds, mean_service, tick, seen, horizon):
    """Marginalize over design loads using a binomial likelihood of arrivals so far.

    Conditional on the total, timestamps are iid. Given the observed count
    the remaining requests have truncated independent timestamp distributions.
    """
    if tick >= PERIODS - 1:
        return (0,), (1.,), (0.,) * horizon
    observed = _exposure(tick)
    unobserved = 1. - observed
    weights = tuple((_exposure(tick + h) - _exposure(tick + h - 1)) / unobserved
                    for h in range(1, horizon + 1))
    totals = [max(1, round(load * beds * PERIODS / mean_service)) for load in LOADS]
    remaining = tuple(n - seen for n in totals if n >= seen)
    if not remaining:
        # Out-of-design counts have no probability under the finite mixture.
        # Use an explicit excess-demand extrapolation, never a future count.
        return (round(seen * unobserved / observed),), (1.,), weights
    # Drop constants shared by all four likelihoods before normalizing.
    logs = [lgamma(k + seen + 1) - lgamma(k + 1) + k * log1p(-observed)
            for k in remaining]
    peak = max(logs)
    mass = [exp(x - peak) for x in logs]
    return remaining, tuple(x / sum(mass) for x in mass), weights


def arrival_mean(arrivals_history, beds, horizon, model):
    counts, probs, weights = _arrival_law(beds, model.design_mean, len(arrivals_history)-1,
                                          sum(arrivals_history), horizon)
    return sum(n * p for n, p in zip(counts, probs)) * sum(weights)


def _uniforms(rng, size, stratified):
    u = rng.random(size)
    if stratified and size > 1:
        # Independent random permutation per patient preserves each world's
        # marginals without inducing common order across different patients.
        u = (rng.permutation(size) + u) / size
    return u


class ForecastV2(old.Forecast):
    """Smooth the initial and current scores with stronger zone preference.

    Sorting by duration allows exact survival truncation by a single lower
    bound. The same donor determines the score increments and duration.
    """
    def __init__(self, profiles, design_mean):
        super().__init__(sorted(profiles, key=old._duration))
        self.design_mean = design_mean
        self._durations = self.durations.tolist()
        self._zones = self.zones.tolist()
        self._scores = self.scores.tolist()
        self._weights = {z: np.where(self.zones == z, 1., OTHER_ZONE) for z in old.ZONES}
        self._legacy = None

    def _base(self, zone, history):
        if zone not in self._weights or not 1 <= len(history) <= old.SCORE_STEPS:
            raise ValueError("Invalid zone or score history")
        key = zone, len(history) - 1, history[0], history[-1]
        cdf = self.cache.get(key)
        if cdf is None:
            distance = (.5 * np.abs(self.scores[:, 0] - history[0])
                        + .5 * np.abs(self.scores[:, key[1]] - history[-1]))
            cdf = np.cumsum(np.exp(-distance) * self._weights[zone])
            cdf /= cdf[-1]
            if len(self.cache) >= old.CACHE_LIMIT:
                self.cache.popitem(last=False)
            self.cache[key] = cdf
        else:
            self.cache.move_to_end(key)
        return cdf

    def _survivors(self, zone, history, spent):
        if spent < 0:
            raise ValueError("Negative service age")
        cdf = self._base(zone, history)
        i = self.durations.searchsorted(spent, side="right")
        # Beyond all training durations, use the original score kernel and
        # impose one further service tick in sample_paths.
        return cdf, cdf[i-1] if 0 < i < len(cdf) else 0.

    def conditional_cdf(self, zone, history, spent):
        cdf, lower = self._survivors(zone, history, spent)
        return np.maximum(0., (cdf - lower) / (1. - lower))

    def release_probability(self, zone, history, spent, horizon):
        """P(service ends by age spent+horizon | still present at age spent)."""
        if horizon < 0:
            raise ValueError("Negative horizon")
        cdf, lower = self._survivors(zone, history, spent)
        if horizon == 0:
            return 0.
        end = self.durations.searchsorted(spent + horizon, side="right")
        return float((cdf[end-1] - lower) / (1. - lower)) if end else 0.

    def conditional_draws(self, zone, history, spent, rng, count, stratified=True):
        cdf, lower = self._survivors(zone, history, spent)
        u = lower + (1. - lower) * _uniforms(rng, count, stratified)
        return cdf.searchsorted(np.minimum(u, np.nextafter(1., 0.)), side="right")

    def continue_scores(self, history, donor):
        end = len(history)
        if end == old.SCORE_STEPS:
            return list(history)
        seq = self._scores[donor]
        delta = history[-1] - seq[end - 1]
        return list(history) + [max(0, min(12, x + delta)) for x in seq[end:]]


def load_training_forecast_v2():
    # Reuse authentication, subject uniqueness and counts from the frozen fit.
    fit = old.load_training_forecast()
    profiles = []
    for path, fingerprint in zip(old.COHORTS, fit.training["cohorts"]):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != fingerprint["sha256"]:
            raise ValueError("Historical cohort changed during fitting")
        profiles.extend(json.loads(raw)["profiles"])
    # Recover the published normalization from historical training subjects.
    first = profiles[:old.EXPECTED_TRAINING[0]]
    ordered = sorted(first, key=lambda p: hashlib.sha256(
        ("stability-split-v1:" + p["profile_id"]).encode()).hexdigest())
    subset = ordered[:len(ordered)//3]
    design_mean = sum(map(old._duration, subset)) / len(subset)
    model = ForecastV2(profiles, design_mean)
    model.training = dict(fit.training, arrival_design_mean=design_mean,
                          load_prior=list(LOADS), other_zone_weight=OTHER_ZONE,
                          kernel="exp(-0.5*(initial_error+current_error))")
    model._legacy = fit
    return model


def sample_paths(rows, previous, admitted, tick, arrivals_history, H, S, seed, model,
                 *, beds=None, mode="stratified"):
    """Generate independent worlds (iid) or randomized LOS and load strata.

    In stratified mode worlds within one call are dependent. Use a new seed
    for validation. The caller should cap H at the remaining planning window.
    """
    if mode == "legacy":
        return old.sample_paths(rows, previous, admitted, tick, arrivals_history, H, S,
                                seed, getattr(model, "_legacy", None) or model, beds=beds)
    if mode not in ("iid", "stratified") or min(H, S) < 1 or tick < 0:
        raise ValueError("Invalid rollout mode or window")
    if beds is None:
        beds = max(60, len(previous))
    if beds <= 0 or beds < len(previous) or not set(previous) <= set(admitted):
        raise ValueError("Invalid capacity or missing admission time")
    if len(arrivals_history) != tick + 1 or min(arrivals_history) < 0:
        raise ValueError("Supply observed arrival counts only through the root")
    rows = sorted(rows, key=lambda r: (r["rank"], r["pid"]))
    ids, ranks = {r["pid"] for r in rows}, {r["rank"] for r in rows}
    if len(ids) != len(rows) or len(ranks) != len(rows) or not set(previous) <= ids:
        raise ValueError("Invalid root patient set")
    rng = np.random.default_rng(seed)
    stratified = mode == "stratified"
    paths = [dict(patients={}, initial=dict(previous), root_tick=tick, horizon=tick+H+1,
                  admitted={p: admitted[p] for p in previous}, step_hours=2) for _ in range(S)]
    for row in rows:
        pid, arrival, history = row["pid"], row["arrival"], row["scores_seen"]
        if (not 0 <= arrival <= tick or len(history) != min(old.SCORE_STEPS, tick-arrival+1)
                or history[0] != row["initial_score"] or history[-1] != row["score"]
                or not all(0 <= v <= 12 for v in history)):
            raise ValueError("Inconsistent observed score prefix")
        incumbent = pid in previous
        if incumbent and not arrival <= admitted[pid] <= tick:
            raise ValueError("Inconsistent incumbent admission time")
        spent = tick-admitted[pid] if incumbent else 0
        draws = model.conditional_draws(row["zone"], history, spent, rng, S, stratified)
        for path, donor in zip(paths, draws):
            path["patients"][pid] = dict(
                pid=pid, rank=row["rank"], zone=row["zone"], arrival=arrival,
                scores=model.continue_scores(history, donor), estimate=row["estimated_los_steps"],
                service_steps=max(spent+1, model._durations[donor]), incumbent=incumbent)

    seen = sum(arrivals_history)
    remaining, probs, weights = _arrival_law(beds, model.design_mean, tick, seen, H)
    posterior = np.cumsum(probs)
    posterior[-1] = 1.
    for path, index in zip(paths, posterior.searchsorted(_uniforms(rng, S, stratified), side="right")):
        n = remaining[index]
        if n == 0:
            continue
        # Last category means arrival after this rollout window.
        counts = rng.multinomial(n, (*weights, max(0., 1.-sum(weights))))[:-1]
        total = int(counts.sum())
        if not total:
            continue
        donors = rng.integers(len(model.durations), size=total)
        max_rank = max(beds//2 + seen + n, max(ranks, default=0), len(ranks)+total)
        new_ranks = rng.choice([r for r in range(1, max_rank+1) if r not in ranks],
                               size=total, replace=False)
        number = 0
        for h, count in enumerate(counts, 1):
            for _ in range(count):
                donor = donors[number]
                scores = model._scores[donor].copy()
                pid = f"F{tick+h:04d}_{number:05d}"
                while pid in path["patients"]:
                    pid = "_" + pid
                path["patients"][pid] = dict(
                    pid=pid, rank=int(new_ranks[number]), zone=model._zones[donor],
                    scores=scores, arrival=tick+h, estimate=model.estimates[old._group(scores[0])],
                    service_steps=model._durations[donor], incumbent=False)
                number += 1
    return paths
