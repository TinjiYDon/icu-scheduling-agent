"""Baseline (hour 24) conditional service distributions for simulated ICU admissions.

Service age starts at simulated admission. Nothing here consumes the following
12 hours of recorded scores, patient identity, future service or queue age.
The only outcome used during fitting is the observed historical residual LOS.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re

import joblib
import numpy as np
from sklearn.ensemble import ExtraTreesRegressor, RandomForestRegressor, HistGradientBoostingClassifier
from threadpoolctl import threadpool_limits

OUT = Path(__file__).resolve().parents[3] / "output/icu_los_research"
BUNDLE = OUT / "los_bundle.joblib"
ZONES = ('CCU', 'MICU', 'SICU', 'NICU')
PRIOR = .025
CATEGORIES = ('sex', 'admission_type')
NUMERIC = ('age', 'hospital_days_before_icu', 'ed_hours_before_icu')


def digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def durations(profiles):
    hours = np.array([p['residual_hours'] for p in profiles], dtype=float)
    if not len(hours) or not np.isfinite(hours).all() or np.any(hours <= 0):
        raise ValueError("Service labels must be finite and positive")
    return np.ceil(hours/2).astype(int)


def make_knots(y):
    if y.max() <= 84:
        raise ValueError("Insufficient training support for the requested forecast horizon")
    grid = np.r_[np.arange(25), np.arange(30, 85, 6), 96, 108, 120, 144, 168,
                 192, 240, 288, 360, 480, 720, 960, 1440, y.max()]
    return np.unique(grid[grid <= y.max()])


def conditional_cdf(knots, curves, spent, horizons):
    """Vectorized P(L<=a+h | L>a) at the specified nonnegative horizons."""
    h = np.asarray(horizons)
    if spent < 0 or h.ndim != 1 or (h < 0).any():
        raise ValueError("Invalid age or horizon")
    query = np.minimum(np.r_[spent, spent+h], knots[-1])
    hi = np.searchsorted(knots, query, side="right").clip(1, len(knots)-1)
    frac = (query-knots[hi-1])/(knots[hi]-knots[hi-1])
    values = curves[:, hi-1]*(1-frac) + curves[:, hi]*frac
    lower = values[:, :1]
    if np.any(lower >= 1):
        raise ValueError("Cannot condition at or past the limit of forecast support")
    return np.clip((values[:, 1:] - lower)/(1-lower), 0., 1.)


def _numeric(profiles, names):
    return np.asarray([[p['features'].get(k) for k in names] for p in profiles], dtype=float)


@dataclass
class Encoder:
    numeric: tuple
    medians: np.ndarray
    categories: dict

    @classmethod
    def fit(cls, profiles, mode):
        if mode == 'score':
            return cls((), np.array([]), {})
        if mode != 'clinical':
            raise ValueError(mode)
        keys = set().union(*(p['features'].keys() for p in profiles))
        names = tuple(sorted(k for k in keys if k in NUMERIC or re.fullmatch(
            r'(lab|vital)_[a-zA-Z0-9_]+_(min|max|last)', k)))
        unknown = keys.difference(names, CATEGORIES)
        if unknown:
            raise ValueError(f"Unrecognized baseline covariates: {sorted(unknown)}")
        x = _numeric(profiles, names)
        if np.isinf(x).any():
            raise ValueError("Non-finite baseline measurement")
        valid = ~np.isnan(x).all(axis=0)
        medians = np.nanmedian(x[:, valid], axis=0)
        names = tuple(k for k, keep in zip(names, valid) if keep)
        categories = {k: sorted(set(str(p['features'].get(k)) for p in profiles)) for k in CATEGORIES}
        return cls(names, medians, categories)

    def transform(self, profiles):
        z = np.asarray([p['zone'] for p in profiles])
        s = np.asarray([p['scores'][0] for p in profiles], dtype=float)
        if not np.isin(z, ZONES).all() or not np.isin(s, range(13)).all():
            raise ValueError("Invalid initial zone or score")
        columns = [s[:, None], z[:, None] == np.asarray(ZONES)]
        for key, levels in self.categories.items():
            x = np.asarray([str(p['features'].get(key)) for p in profiles])
            columns.append(x[:, None] == np.asarray(levels))
        if self.numeric:
            raw = _numeric(profiles, self.numeric)
            missing = np.isnan(raw)
            columns.extend([np.where(missing, self.medians, raw), missing])
        x = np.column_stack(columns).astype(np.float32)
        if not np.isfinite(x).all():
            raise ValueError("Invalid baseline matrix")
        return x


@dataclass
class Model:
    encoder: Encoder
    estimator: object
    knots: np.ndarray
    prior: np.ndarray
    hazard_grid: np.ndarray | None = None

    def predict(self, profiles):
        x = self.encoder.transform(profiles)
        if self.hazard_grid is None:
            inside = self.estimator.predict(x)
            curve = np.column_stack([np.zeros(len(x)), inside, np.ones(len(x))])
        else:
            # Predict for every interval, conditional on survival at its left endpoint.
            grid = self.hazard_grid
            n = len(grid)-2
            expand = np.column_stack([np.repeat(x, n, axis=0),
                                      np.tile(np.arange(n, dtype=np.float32), len(x))])
            hazard = self.estimator.predict_proba(expand)[:, 1].reshape(len(x), n)
            endpoints = np.column_stack([np.zeros(len(x)), 1-np.cumprod(1-hazard, axis=1),
                                         np.ones(len(x))])
            # Spread within-bin probability according to the training marginal;
            # all reported curves and simulation draws share these same knots.
            q = self.prior
            right = np.searchsorted(grid, self.knots).clip(1)
            left = right-1
            hi, lo = np.searchsorted(self.knots, grid[right]), np.searchsorted(self.knots, grid[left])
            frac = np.divide(q-q[lo], q[hi]-q[lo],
                             out=(self.knots-grid[left])/(grid[right]-grid[left]),
                             where=q[hi] > q[lo])
            curve = endpoints[:, left] + (endpoints[:, right]-endpoints[:, left])*frac
        curve = np.clip(curve*(1-PRIOR) + self.prior*PRIOR, 0., 1.)
        curve[:, 0], curve[:, -1] = 0., 1.
        if not np.isfinite(curve).all() or np.any(np.diff(curve, axis=1) < -1e-10):
            raise ValueError("Invalid service distribution")
        return np.maximum.accumulate(curve, axis=1)


def fit_model(profiles, y, knots, mode, config, workers):
    encoder = Encoder.fit(profiles, mode)
    x = encoder.transform(profiles)
    prior = np.mean(y[:, None] <= knots, axis=0)
    family, rounds, leaf = config['family'], config['iterations'], config['leaf']
    grid = None
    if family in ('extra', 'forest'):
        factory = ExtraTreesRegressor if family == 'extra' else RandomForestRegressor
        estimator = factory(n_estimators=rounds, min_samples_leaf=leaf, max_features=.5,
                            n_jobs=workers, random_state=1729)
        estimator.fit(x, (y[:, None] <= knots[1:-1]).astype(float))
        # Keep deterministic aggregation and avoid nested pools in schedule workers.
        estimator.n_jobs = 1
    elif family == 'hazard':
        grid = np.unique(np.r_[1, 3, 6, 9, 12, 15, 18, 21, knots[knots >= 24], 0])
        # A person contributes precisely the risk intervals they enter. The last
        # interval ends at the largest training duration and has hazard one.
        rows, interval = np.nonzero(y[:, None] > grid[:-2])
        design = np.column_stack([x[rows], interval.astype(np.float32)])
        event = y[rows] <= grid[interval+1]
        estimator = HistGradientBoostingClassifier(
            max_iter=rounds, learning_rate=.075, max_leaf_nodes=15, min_samples_leaf=leaf,
            l2_regularization=4., early_stopping=False, random_state=1729)
        estimator.fit(design, event)
    else:
        raise ValueError(family)
    return Model(encoder, estimator, knots, prior, grid)


@dataclass
class Bundle:
    selected: dict
    models: dict

    def predict_curves(self, profiles, mode='clinical'):
        """Return two-hour integer knots and CDF by patient using only h24 observations."""
        items = list(profiles)
        if not items or mode not in ('clinical', 'score'):
            raise ValueError("Expected a nonempty batch and clinical or score mode")
        members = self.models[mode]
        with threadpool_limits(limits=1):
            values = np.mean([m.predict(items) for m in members], axis=0)
        return members[0].knots.copy(), values


def load_bundle():
    """Load the local, frozen model only after verifying its training artifact hash."""
    manifest = json.loads((OUT / 'prediction_selection.json').read_bytes())
    if manifest['bundle_sha256'] != digest(BUNDLE) or manifest['source_sha256'][Path(__file__).name] != digest(__file__):
        raise ValueError("Frozen LOS model or source changed")
    obj = joblib.load(BUNDLE)
    if obj.selected != manifest['selected']:
        raise ValueError("Model selection differs from manifest")
    return obj

