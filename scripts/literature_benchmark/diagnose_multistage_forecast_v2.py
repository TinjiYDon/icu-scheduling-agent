"""Reproducible development diagnostics. No seventh-cohort input is loaded."""
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path

import numpy as np

import multistage_forecast as old
import multistage_forecast_v2 as v2

SOURCE = old.ROOT / "output/icu_multistage_research"
OUTPUT = old.ROOT / "output/icu_multistage_refinement/forecast_diagnostics.json"
HORIZONS = np.array([1, 3, 6, 12, 24])
HIGH = 4
GRID = ((.25, 1.75, 0), (.1, 1.75, 0), (.03, 1.75, 0), (.03, 1., 0),
        (.03, .5, 0), (.1, .5, 0), (.1, 1., 0), (.05, 1., .5),
        (.05, 1., 1.5), (.05, 1., 4), (.05, 1., 7), (.05, 1., -1),
        (.3, 1., 0), (.05, 0., 0), (.02, 0., 0), (1., 0., 0))
STATES = (("applicant", 0, 0), ("applicant", 3, 0), ("applicant", 6, 0),
          ("incumbent", 3, 3), ("incumbent", 6, 12),
          ("incumbent", 6, 24), ("incumbent", 6, 48))


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def arrivals(stage, model):
    raw = (SOURCE / (stage + ".json")).read_bytes()
    scenarios = json.loads(raw)["scenarios"]
    result = dict(scenarios=len(scenarios), source_sha256=_sha(raw), by_horizon={})
    for horizon in (1, 3, 5):
        rows = defaultdict(list)
        for rec in scenarios:
            scene = rec["scenario"]
            beds = len(scene["zones"])
            # Keep the future label vector local to this offline evaluator.
            actual = np.bincount([p["arrival"] for p in scene["patients"].values()
                                  if not p["incumbent"]], minlength=scene["horizon"]).tolist()
            for t in range(scene["horizon"] - horizon):
                seen = actual[:t+1]
                recent = seen[-old.RATE_WINDOW:]
                prior = old.OLD_SCENARIO_LOAD_MEAN * beds / model.mean_duration
                shape = old.PRIOR_PERIODS * prior + sum(recent)
                rate = old.PRIOR_PERIODS + len(recent)
                legacy = horizon * shape / rate, (rate / (rate+horizon)) ** shape
                counts, probs, w = v2._arrival_law(beds, model.design_mean, t, sum(seen), horizon)
                zero = sum(p * max(0, 1-sum(w)) ** n for n, p in zip(counts, probs))
                revised = v2.arrival_mean(seen, beds, horizon, model), zero
                truth = sum(actual[t+1:t+1+horizon])
                for mode, (pred, no_requests) in (("legacy", legacy), ("v2", revised)):
                    err = pred - truth
                    for part in ("all", "early" if t < 12 else "transition" if t < 20 else "late"):
                        rows[mode, part].append((err, abs(err), err**2, (no_requests-(truth == 0))**2))
        summaries = {"legacy": {}, "v2": {}}
        for (mode, part), values in rows.items():
            bias, mae, mse, brier = np.mean(values, axis=0)
            summaries[mode][part] = dict(roots=len(values), bias=bias, mae=mae,
                                         rmse=math.sqrt(mse), brier_no_arrival=brier)
        result["by_horizon"][str(horizon)] = summaries
    return result


def _score_summary(model, history, probs, truth):
    age = len(history)-1
    last = history[-1]
    future = np.clip(last + model.scores[:, age+1:] - model.scores[:, age:age+1], 0, 12)
    avg = (probs[:, None] * future).sum(axis=0)
    # Median is appropriate for absolute loss. The stochastic rollout always
    # uses uncollapsed donor increments, never a sequence of point estimates.
    cdfs = np.array([np.bincount(col, weights=probs, minlength=13).cumsum() for col in future.T])
    med = (cdfs < .5).sum(axis=1)
    change = (probs[:, None] * (future != last)).sum(axis=0)
    high = (probs[:, None] * (future >= HIGH)).sum(axis=0)
    return [
        np.abs(avg-truth).mean(), np.abs(med-truth).mean(), np.abs(last-truth).mean(),
        ((avg-truth)**2).mean(), ((last-truth)**2).mean(),
        ((change-(truth != last))**2).mean(), (truth != last).mean(),
        ((high-(truth >= HIGH))**2).mean(), ((truth >= HIGH) != (last >= HIGH)).mean(),
        (avg-truth).mean(),
    ]


def clinical(profiles, model):
    test = old.Forecast(profiles)
    results = {}
    # Applicants have not started service even if they have already waited.
    for kind, elapsed, spent in STATES:
        groups = defaultdict(list)
        for j, p in enumerate(profiles):
            if test.durations[j] > spent:
                groups[p["zone"], tuple(p["scores"][:elapsed+1])].append(j)
        at_risk = sum(map(len, groups.values()))
        errors = np.zeros((4, len(HORIZONS)))
        scores = np.zeros(10)
        for (zone, history), ids in groups.items():
            cdf = model.conditional_cdf(zone, history, spent)
            probs = np.diff(cdf, prepend=0.)
            prob = np.array([probs[model.durations <= spent+h].sum() for h in HORIZONS])
            truth = test.durations[ids, None] <= spent+HORIZONS
            err = prob-truth
            errors[0] += (err**2).sum(axis=0)
            errors[1] += err.sum(axis=0)
            errors[2] += len(ids) * prob
            errors[3] += truth.sum(axis=0)
            if elapsed < 6:
                scores += len(ids) * np.array(_score_summary(
                    model, history, probs, test.scores[ids, elapsed+1:]))
        brier, bias, mean_pred, mean_observed = (errors/at_risk).tolist()
        row = dict(at_risk=at_risk, brier=brier, bias=bias, mean_release=mean_pred,
                   observed_release=mean_observed, elapsed=elapsed, spent=spent)
        if elapsed < 6:
            keys = ("mean_mae", "median_mae", "persistence_mae", "mean_mse", "persistence_mse",
                    "change_brier", "persistence_change_brier", "high_brier",
                    "persistence_high_brier", "mean_bias")
            row["score"] = dict(zip(keys, (scores/at_risk).tolist()))
        results[f"{kind}_{spent if kind == 'incumbent' else elapsed}"] = row
    return results


def development_grid(train, profiles):
    """Exploratory alternatives, not a second validation or a fitted estimator.

    Scores use the two applicant snapshots with unobserved subsequent scores.
    The exploratory threshold of 7 is kept distinct from operational HIGH=4.
    """
    test = old.Forecast(profiles)
    totals = np.zeros((len(GRID), 7))
    denominator = np.zeros(7)
    for kind, age, spent in STATES:
        groups = defaultdict(list)
        for j, (z, scores, d) in enumerate(zip(test.zones, test.scores, test.durations)):
            if d > spent:
                groups[z, scores[0], scores[age]].append(j)
        survived = train.durations > spent
        for (zone, initial, current), idx in groups.items():
            last_error = abs(train.scores[:, age]-current)
            distance = .5*(abs(train.scores[:, 0]-initial)+last_error)
            w = np.array([survived*np.where(train.zones == zone, 1., z)
                          * np.exp(-s*distance-c*last_error) for z, s, c in GRID])
            w /= w.sum(axis=1, keepdims=True)
            pred = w @ (train.durations[:, None] <= spent+HORIZONS)
            brier = (pred[:, None, :]-(test.durations[idx, None] <= spent+HORIZONS))**2
            totals[:, 0] += brier.mean(axis=-1).sum(axis=1)
            totals[:, 1] += brier[:, :, :3].mean(axis=-1).sum(axis=1)
            denominator[:2] += len(idx)
            if kind == "applicant":
                totals[:, 2] += brier.mean(axis=-1).sum(axis=1)
                denominator[2] += len(idx)
                if age < 6:
                    future = np.clip(train.scores[:, age+1:]-train.scores[:, age:age+1]+current, 0, 12)
                    actual = test.scores[idx, age+1:]
                    err = (w @ future)[:, None, :]-actual
                    totals[:, 3] += abs(err).mean(axis=-1).sum(axis=1)
                    totals[:, 4] += (err**2).mean(axis=-1).sum(axis=1)
                    for i, flag in enumerate((lambda x: x != current, lambda x: x >= 7), 5):
                        delta = (w @ flag(future))[:, None, :]-flag(actual)
                        totals[:, i] += (delta**2).mean(axis=-1).sum(axis=1)
                    denominator[3:] += len(idx)
    keys = ("release_brier", "short_release_brier", "applicant_release_brier",
            "score_mean_mae", "score_mean_mse", "change_brier", "exploratory_ge7_brier")
    return [dict(other_zone=z, initial_weight=s/2, current_weight=s/2+c,
                 **dict(zip(keys, row))) for (z, s, c), row in zip(GRID, (totals/denominator).tolist())]


def finite_sample(profiles, model):
    """Paired fixed-seed S=4/8 simulation on all eligible clinical records.

    At a release threshold, iid variance is p(1-p)/S and randomized
    stratification leaves one Bernoulli trial with success frac(Sp), scaled
    by 1/S. Both estimated and theoretical Monte Carlo errors are reported.
    """
    result = {}
    for samples in (4, 8):
        for stratified in (False, True):
            rng = np.random.default_rng(240102)
            stats = []
            for p in profiles:
                d = old._duration(p)
                for spent in (0, 3, 12, 24, 48):
                    if d <= spent:
                        continue
                    hist = p["scores"][:min(6, spent)+1]
                    exact = model.release_probability(p["zone"], hist, spent, 3)
                    index = model.conditional_draws(p["zone"], hist, spent, rng, samples, stratified)
                    pred = (model.durations[index] <= spent+3).mean()
                    frac = samples * exact % 1
                    var = frac*(1-frac)/samples**2 if stratified else exact*(1-exact)/samples
                    truth = d <= spent+3
                    stats.append([(pred-exact)**2, var, pred-truth,
                                  (pred-truth)**2, (exact-truth)**2, (exact-truth)**2+var])
            keys = ("mc_mse", "mc_variance_theoretical", "bias", "sample_brier",
                    "exact_brier", "expected_sample_brier")
            name = ("stratified_" if stratified else "iid_") + str(samples)
            result[name] = dict(records=len(stats), **dict(zip(keys, np.mean(stats, axis=0).tolist())))
    return result


def run():
    model = v2.load_training_forecast_v2()
    chain = [row["sha256"] for row in model.training["cohorts"]]
    result = dict(training=model.training, release_horizons=HORIZONS.tolist(), high_score=HIGH,
                  role="Both fifth and sixth are development, not independent confirmation.",
                  arrival_phase="early t<12, transition 12..19, late t>=20. Only complete windows.",
                  finite_sample="Three-step release, all five service ages. Repeated patients, "
                                "marginal descriptive metrics only. No independent observations assumed.",
                  code_sha256={p.name: _sha(p.read_bytes()) for p in
                               [Path(__file__), Path(v2.__file__), Path(old.__file__)]})
    pools = [json.loads(path.read_bytes())["profiles"] for path in old.COHORTS]
    result["exploratory_grid"] = dict(
        choice="Manual tradeoff, not a unique optimum. Other-zone multiplier 0.03, initial and "
               "current weights 0.5 each. One negative-weight stress probe included. "
               "The legacy forecast has a different kernel and is reported separately.",
        first_three_to_fourth=development_grid(old.Forecast(sum(pools[:3], [])), pools[3]))
    for target, path, stage in [("fifth", old.DEVELOPMENT, "development"),
                                ("sixth", SOURCE/"clinical_cohort.json", "confirmation")]:
        raw = path.read_bytes()
        cohort = json.loads(raw)
        if chain != [r["sha256"] for r in cohort["metadata"]["prior_cohorts"]]:
            raise ValueError("Development chain mismatch")
        chain.append(_sha(raw))
        profiles = cohort["profiles"]
        result[target] = dict(subjects=len(profiles), sha256=chain[-1], arrivals=arrivals(stage, model),
                              legacy=clinical(profiles, model._legacy), v2=clinical(profiles, model),
                              finite_sample=finite_sample(profiles, model))
        result["exploratory_grid"]["first_four_to_"+target] = grid = development_grid(model._legacy, profiles)
        values = result[target]
        values["release_brier_weighted_by_at_risk"] = {
            name: float(np.average([np.mean(v["brier"]) for v in values[name].values()],
                                   weights=[v["at_risk"] for v in values[name].values()]))
            for name in ("legacy", "v2")}
        if not math.isclose(grid[3]["release_brier"], values["release_brier_weighted_by_at_risk"]["v2"]):
            raise AssertionError("Selected grid and fitted model disagree")
    return result


if __name__ == "__main__":
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(run(), indent=2, allow_nan=False)+"\n", encoding="utf-8")
    print(OUTPUT)
