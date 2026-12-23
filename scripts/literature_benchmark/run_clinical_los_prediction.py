"""Train on cohorts 1–6, choose on cohort 7, and evaluate once after scheduling freeze."""
from __future__ import annotations

import argparse
import json
import platform
from pathlib import Path

import joblib
import numpy as np
import sklearn
from threadpoolctl import threadpool_limits

import clinical_los_model as los
import multistage_forecast_v2 as previous

OUT = los.OUT
AGES = (0, 3, 12, 24, 48)
HORIZONS = (1, 3, 6, 12, 24)
TRAIN = OUT / 'train_profiles.json'
DEV = OUT / 'dev_profiles.json'
SELECTION = OUT / 'prediction_selection.json'
FINAL = OUT / 'final_selection.json'
VALIDATED = OUT / 'development_validation.json'


def selftest():
    """Synthetic-only tests. No extraction or fitted artifacts required."""
    rng = np.random.default_rng(7)
    people = [dict(profile_id=str(i), zone=los.ZONES[i % 4], scores=[i % 6] * 7,
                   residual_hours=2 * (1 + i % 110),
                   features=dict(age=40 + i % 20, sex='M' if i % 2 else 'F',
                                 lab_test_last=None if i % 3 else float(rng.random())))
              for i in range(360)]
    cases = people[:17]
    targets = los.durations(people)
    knots = los.make_knots(targets)
    for method in ('extra', 'forest', 'hazard'):
        config = dict(family=method, iterations=4, leaf=10)
        for mode in ('clinical', 'score'):
            fitted = los.fit_model(people, targets, knots, mode, config, 1)
            cdf = fitted.predict(cases)
            assert cdf.shape == (17, len(knots))
            assert np.all(cdf[:, 0] == 0) and np.all(cdf[:, -1] == 1)
            assert np.all(np.diff(cdf, axis=1) >= 0)
            redacted = [dict(zone=p['zone'], scores=p['scores'][:1],
                             features=p['features'] if mode == 'clinical' else {}) for p in cases]
            assert np.array_equal(cdf, fitted.predict(redacted))
            altered = [dict(p, profile_id='changed', scores=[p['scores'][0]] + [12]*6,
                            residual_hours=1e8, features=dict(p['features'], id='withheld',
                            discharge_time=500)) for p in cases]
            assert np.array_equal(cdf, fitted.predict(altered))
            for age in AGES:
                probs = los.conditional_cdf(knots, cdf, age, [0, 1, 6, 24])
                assert np.all(probs[:, 0] == 0) and np.all(np.diff(probs, axis=1) >= 0)
                for i in range(len(cases)):
                    a, b = np.interp([age, age+6], knots, cdf[i])
                    assert abs(probs[i, 2] - (b-a)/(1-a)) < 1e-12
    assert np.array_equal(los.durations([dict(residual_hours=h) for h in (.1, 2., 2.01)]), [1, 1, 2])
    print('PASS: 3 families × 2 modes, monotone CDF, redaction, unseen future, LOS rounding, conditional release.')


GRID = {
    'extra': dict(family='extra', iterations=144, leaf=12),
    'forest': dict(family='forest', iterations=144, leaf=20),
    'hazard': dict(family='hazard', iterations=120, leaf=120),
    'hazard_long': dict(family='hazard', iterations=225, leaf=120),
}
MIXES = {'forest_hazard': ('forest', 'hazard'), 'forest_hazard_long': ('forest', 'hazard_long'),
         'three_way': ('extra', 'forest', 'hazard')}
BOOTSTRAPS = 10000


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def load(path):
    return json.loads(path.read_bytes())


def save(path, payload):
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2)
    if path.exists():
        require(load(path) == json.loads(raw), f"Refusing to overwrite {path.name} with different results")
        return
    with path.open('x', encoding='utf8') as f:
        f.write(raw)


def read_split(path, expected=None):
    obj = load(path)
    m, p = obj['metadata'], obj['profiles']
    require(m['split'] == path.stem and len(p) == m['profiles'] and (expected is None or len(p) == expected),
            "Inconsistent split or cohort size")
    require(len({r['profile_id'] for r in p}) == len(p), "Duplicate cohort identifiers")
    require(all(sorted(r['features']) == m['feature_keys'] and len(r['scores']) == 7 for r in p),
            "Unexpected feature schema")
    return p


def versions():
    return {'python': platform.python_version(), 'numpy': np.__version__,
            'sklearn': sklearn.__version__, 'joblib': joblib.__version__}


def sources():
    return {Path(path).name: los.digest(path) for path in (
        __file__, los.__file__, previous.__file__, previous.old.__file__)}


def historical(model, profiles, spent):
    """Reproduce V2 with immediate admission: observed score prefix through service age.
    Post-h24 scores here are for the historical comparator alone. The baseline
    models never use those values; the applicant comparison uses initial scores only.
    """
    knots, first = np.unique(model.durations, return_index=True)
    ends = np.r_[first[1:], len(model.durations)]-1
    # Unconditional CDF under each visible score prefix; condition in evaluate().
    curves = np.asarray([model._base(p['zone'], tuple(p['scores'][:min(spent, 6)+1]))[ends]
                         for p in profiles])
    return np.r_[0, knots], np.column_stack([np.zeros(len(profiles)), curves])


def evaluate(profiles, forecast):
    """Average over (eligible patient, service age, horizon) triples.
    Keep numerator / denominator pairs at patient level for matched resampling.
    """
    y = los.durations(profiles)
    n = len(profiles)
    numer, denom = np.zeros(n), np.zeros(n)
    summary = {}
    for age in AGES:
        risk = y > age
        rows = np.flatnonzero(risk)
        remain = y[risk]-age
        if callable(forecast):
            knots, cdf = forecast([profiles[i] for i in rows], age)
        else:
            knots, cdf = forecast[0], forecast[1][risk]
        require(cdf.shape == (len(rows), len(knots)) and np.all(np.diff(cdf, axis=1) >= 0)
                and np.all(cdf[:, 0] == 0) and np.all(cdf[:, -1] == 1), "Invalid CDF")
        # All labels include the service step containing the release.
        f = los.conditional_cdf(knots, cdf, age, np.arange(25))
        pred = f[:, HORIZONS]
        truth = remain[:, None] <= np.asarray(HORIZONS)
        squared = (pred-truth)**2
        numer[rows] += squared.sum(axis=1)
        denom[rows] += len(HORIZONS)
        extra = {}
        if age == 0:
            initial = squared.mean(axis=1)
        for steps in (12, 24):
            mean_occ = np.sum(1-f[:, :steps], axis=1)
            err = 2*(mean_occ-np.minimum(remain, steps))
            extra[f'restricted_{2*steps}h_mae_h'] = float(np.abs(err).mean())
            extra[f'restricted_{2*steps}h_bias_h'] = float(err.mean())
        # Conditional median LOC at the first integer step whose CDF reaches 0.5.
        grid = knots[knots > age]
        cond = los.conditional_cdf(knots, cdf, age, grid-age)
        crossing = np.argmax(cond >= .5, axis=1)
        x = np.r_[0, grid-age]
        probs = np.column_stack([np.zeros(len(rows)), cond])
        ar = np.arange(len(rows))
        left = probs[ar, crossing]
        right = probs[ar, crossing+1]
        mid = x[crossing]+(.5-left)/(right-left)*(x[crossing+1]-x[crossing])
        ae = 2*np.abs(np.ceil(mid-1.e-12)-remain)
        summary[str(age)] = dict(at_risk=len(rows), brier=float(squared.mean()),
                                 brier_by_horizon=squared.mean(axis=0).tolist(),
                                 mean_predicted=pred.mean(axis=0).tolist(),
                                 mean_observed=truth.mean(axis=0).tolist(),
                                 bias=(pred-truth).mean(axis=0).tolist(),
                                 median_prediction_mae_h=float(ae.mean()),
                                 median_prediction_medae_h=float(np.median(ae)), **extra)
    return (dict(subjects=n, at_risk_observations=int(denom.sum()),
                 overall_brier=float(numer.sum()/denom.sum()), initial_brier=float(initial.mean()),
                 by_age=summary), (numer, denom, initial))


def paired(a, b):
    """Percentile bootstrap, retaining complete patient histories in each draw."""
    require(np.array_equal(a[1], b[1]), "At-risk sets differ")
    n = len(a[0])
    diff = a[0]-b[0]
    initial = a[2]-b[2]
    rng = np.random.default_rng(330727)
    draws = []
    for offset in range(0, BOOTSTRAPS, 200):
        rows = rng.integers(n, size=(min(200, BOOTSTRAPS-offset), n))
        draws.append(np.column_stack([diff[rows].sum(axis=1)/a[1][rows].sum(axis=1),
                                      initial[rows].mean(axis=1)]))
    values = np.concatenate(draws)
    return {key: dict(difference=float(diff.sum()/a[1].sum() if i == 0 else initial.mean()),
                      ci95=np.quantile(values[:, i], [.025, .975]).tolist(),
                      upper95=float(np.quantile(values[:, i], .95)))
            for i, key in enumerate(('overall_brier', 'initial_brier'))}


def assess(bundle, profiles):
    results, records = {}, {}
    prior = previous.load_training_forecast_v2()
    for name in ('clinical', 'score', 'v2'):
        if name == 'v2':
            forecast = lambda subset, age: historical(prior, subset, age)
        else:
            forecast = bundle.predict_curves(profiles, mode=name)
            stripped = [dict(zone=p['zone'], scores=p['scores'][:1], features=p['features'])
                        for p in profiles]
            require(np.array_equal(forecast[1], bundle.predict_curves(stripped, mode=name)[1]),
                    "Forecast changed when identifiers and future observations were hidden")
        results[name], records[name] = evaluate(profiles, forecast)
    return dict(metrics=results, old_training=prior.training, redacted_test_passed=True,
                paired_differences={f'clinical_minus_{other}': paired(records['clinical'], records[other])
                                    for other in ('score', 'v2')})


def development(workers):
    if SELECTION.exists():
        verify_frozen()
        print("Verified frozen model", load(SELECTION)['selected'])
        return
    require(not FINAL.exists(), "Scheduling choice already frozen")
    train, dev = read_split(TRAIN, 7456), read_split(DEV, 1297)
    require(not {p['profile_id'] for p in train}.intersection(p['profile_id'] for p in dev),
            "Training and development identifiers overlap")
    labels = los.durations(train)
    knots = los.make_knots(labels)
    models, curves, metrics = {}, {}, {}
    for name, config in GRID.items():
        model = los.fit_model(train, labels, knots, 'clinical', config, workers)
        curves[name] = model.predict(dev)
        models[name] = model
        metrics[name] = evaluate(dev, (knots, curves[name]))[0]
        print(name, metrics[name]['overall_brier'], metrics[name]['initial_brier'], flush=True)
    for name, members in MIXES.items():
        curve = np.mean([curves[k] for k in members], axis=0)
        metrics[name] = evaluate(dev, (knots, curve))[0]
        print(name, metrics[name]['overall_brier'], metrics[name]['initial_brier'], flush=True)
    chosen = min(metrics, key=lambda k: (metrics[k]['overall_brier'], metrics[k]['initial_brier'], k))
    keys = MIXES.get(chosen, (chosen,))
    selected = dict(name=chosen, components=[GRID[k] for k in keys])
    score = [los.fit_model(train, labels, knots, 'score', GRID[k], workers) for k in keys]
    bundle = los.Bundle(selected, dict(clinical=[models[k] for k in keys], score=score))
    result = assess(bundle, dev)
    require(result['metrics']['clinical'] == metrics[chosen], "Selected forecast failed to reproduce")
    # No development cases enter fitted models. Serialize only frozen estimators and training summaries.
    joblib.dump(bundle, los.BUNDLE, compress=3)
    reloaded = joblib.load(los.BUNDLE)
    for mode in ('clinical', 'score'):
        require(np.array_equal(bundle.predict_curves(dev, mode)[1], reloaded.predict_curves(dev, mode)[1]),
                "Model changed after serialization")
    encoder = models[keys[0]].encoder
    save(SELECTION, dict(
        train_sha256=los.digest(TRAIN), dev_sha256=los.digest(DEV), bundle_sha256=los.digest(los.BUNDLE),
        source_sha256=sources(), versions=versions(), train_subjects=len(train), dev_subjects=len(dev),
        selection='Minimum dev overall Brier over all at-risk subject/age/horizon triples, then initial Brier and name.',
        inputs='Zone, initial score, h24 demographics, lab and vital summaries. Training-median imputation with missing flags and training categorical levels. Score comparator uses zone and initial score only.',
        service='ceil(historical h24 residual hours / 2), with simulated clock starting at admission. No waiting time subtracted.',
        metrics_definition='At risk if LOS>age. V2 assumes immediate admission for incumbent score history. Restricted means sum S(a+j)/S(a) for j=0..H-1. Paired patient bootstrap for clinical minus control, negative favors clinical.',
        prior_weight=los.PRIOR, knots=knots.tolist(), ages=AGES, horizons=HORIZONS, bootstrap_draws=BOOTSTRAPS,
        numeric=list(encoder.numeric), categories=encoder.categories, encoded_width=encoder.transform(train[:1]).shape[1],
        candidates=GRID, equal_weight_mixes=MIXES, development_metrics=metrics, selected=selected,
        **result))
    verify_frozen()
    print(chosen, {k:v['overall_brier'] for k,v in result['metrics'].items()}, flush=True)


def verify_frozen():
    meta = load(SELECTION)
    require(meta['source_sha256'] == sources() and meta['train_sha256'] == los.digest(TRAIN)
            and meta['dev_sha256'] == los.digest(DEV) and meta['versions'] == versions(),
            "Source, dependency or training data drift")
    return los.load_bundle()


def confirmation():
    # No access to the eighth file until both the forecast and the downstream
    # scheduling policy have their own frozen, verified development choices.
    bundle = verify_frozen()
    validation = load(VALIDATED)
    require(validation['status'] == 'passed' and validation['final_selection_sha256'] == los.digest(FINAL),
            "Scheduling validation missing or out of date")
    require(load(FINAL)['prediction_selection_sha256'] == los.digest(SELECTION),
            "Scheduling protocol refers to a different forecast")
    test_path = OUT / 'sealed_test_profiles.json'
    audit = load(OUT / 'cohort_audit.json')
    require(audit['disjoint_subjects'] and audit['uses_no_post_h24_predictors'] and all(
        audit['files'][p.stem]['sha256'] == los.digest(p) for p in (TRAIN, DEV, test_path)),
        "Cohorts or feature provenance changed")
    test = read_split(test_path, audit['files'][test_path.stem]['count'])
    historical_ids = {p['profile_id'] for path in (TRAIN, DEV) for p in load(path)['profiles']}
    require(not historical_ids.intersection(p['profile_id'] for p in test), "Held-out IDs overlap")
    result = assess(bundle, test)
    require(result['old_training'] == load(SELECTION)['old_training'], "Historical V2 comparator changed")
    save(OUT / 'prediction_confirmation.json', dict(
        test_sha256=los.digest(test_path), prediction_selection_sha256=los.digest(SELECTION),
        final_selection_sha256=los.digest(FINAL), development_validation_sha256=los.digest(VALIDATED),
        selected=bundle.selected, ages=AGES, horizons=HORIZONS, bootstrap_draws=BOOTSTRAPS, **result))
    print('Confirmation', {k:v['overall_brier'] for k, v in result['metrics'].items()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('selftest', 'development', 'confirmation'))
    parser.add_argument('--workers', type=int, default=4, choices=range(1, 7))
    args = parser.parse_args()
    with threadpool_limits(limits=args.workers):
        if args.action == 'development':
            development(args.workers)
        elif args.action == 'confirmation':
            confirmation()
        else:
            selftest()


