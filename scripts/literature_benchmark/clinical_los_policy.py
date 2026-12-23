"""Use learned baseline LOS distributions in the fixed-admission-roster policy.

Each observed patient carries a predicted CDF computed solely from their h24
baseline. Service age conditions that CDF; waiting age never does. Score paths
and future arrivals retain the previous model, coupled to the new known-patient
LOS via the very same randomized stratified quantile used for the old donor.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from random import Random
from time import perf_counter

import numpy as np

from evaluation import check_assignment
from multistage_frontier import generate_candidates, _variants
from multistage_forecast_v2 import arrival_mean, sample_paths, _uniforms
from multistage_policy import mean_value, rank_value, safeguarded
from multistage_policy_v2 import cost_candidate, legacy_waiting_cost, rollout, waiting_policy, severe
from multistage_roster_policy import RosterConfig, RosterPolicy


@dataclass(frozen=True)
class ClinicalConfig(RosterConfig):
    anchor: str = "clinical"
    forecast_mode: str = "clinical"


def visible_los(rows, patients):
    """The caller attaches only precomputed baseline predictions to visible rows."""
    for row in rows:
        p = patients[row["pid"]]
        row["clinical_cdf"] = p["clinical_cdf"]
        row["score_cdf"] = p["score_cdf"]


def conditional_release(knots, cdf, spent, horizons):
    """P(L <= spent+h | L > spent), using the integer service-time CDF."""
    if spent < 0:
        raise ValueError("Service age cannot be negative")
    lower = np.interp(spent, knots, cdf)
    horizon = np.asarray(horizons)
    if lower >= 1.0:
        return np.where(horizon > 0, 1., 0.)
    return np.clip((np.interp(spent+horizon, knots, cdf)-lower)/(1-lower), 0., 1.)


def conditional_duration(knots, cdf, spent, uniforms):
    """Discrete inverse-CDF draw under survival to the actual service age."""
    grid = np.asarray(knots)
    cumulative = np.asarray(cdf)
    lower = np.interp(spent, grid, cumulative)
    if lower >= 1.0:
        return np.full(len(uniforms), spent+1, dtype=int)
    u = np.minimum(lower+(1-lower)*uniforms, np.nextafter(1., 0.))
    hi = np.searchsorted(cumulative, u, side="right")
    hi = np.clip(hi, 1, len(grid)-1)
    lo = hi-1
    width = cumulative[hi]-cumulative[lo]
    position = np.divide(u-cumulative[lo], width, out=np.zeros_like(u), where=width>0)
    duration = np.ceil(grid[lo]+position*(grid[hi]-grid[lo])).astype(int)
    return np.maximum(spent+1, duration)


class QuantileRecorder:
    """Delegate to V2 while recording the uniform draw used for every root donor."""
    def __init__(self, base):
        self.base = base
        self.draws = []

    def __getattr__(self, key):
        return getattr(self.base, key)

    def conditional_draws(self, zone, history, spent, rng, count, stratified=True):
        cdf, lower = self.base._survivors(zone, history, spent)
        uniforms = _uniforms(rng, count, stratified)
        self.draws.append((zone, tuple(history), spent, uniforms))
        u = lower+(1-lower)*uniforms
        return cdf.searchsorted(np.minimum(u, np.nextafter(1., 0.)), side="right")


def clinical_paths(rows, prev, admitted, tick, arrivals, H, S, seed, model, knots, mode, *, beds):
    """Preserve old random draws and score/arrival paths, transport known LOS quantiles."""
    if mode == "v2":
        return sample_paths(rows, prev, admitted, tick, arrivals, H, S, seed, model, beds=beds)
    recorder = QuantileRecorder(model)
    worlds = sample_paths(rows, prev, admitted, tick, arrivals, H, S, seed, recorder, beds=beds)
    ordered = sorted(rows, key=lambda r: (r["rank"], r["pid"]))
    if len(ordered) != len(recorder.draws):
        raise AssertionError("Root quantile count differs")
    for row, (zone, history, age, u) in zip(ordered, recorder.draws):
        pid = row["pid"]
        spent = tick-admitted[pid] if pid in prev else 0
        if (zone, history, age) != (row["zone"], tuple(row["scores_seen"]), spent):
            raise AssertionError("Root quantile belongs to another observation")
        for world, duration in zip(worlds, conditional_duration(knots, row[mode+"_cdf"], spent, u)):
            world["patients"][pid]["service_steps"] = int(duration)
    return worlds


def clinical_admission_cost(rows, zones, prev, admitted, tick, arrivals, forecast, knots,
                            *, mode, horizon, age_weight):
    """Expected occupancy burden weighted by projected congestion, on baseline CDFs."""
    pending = [r for r in rows if r["pid"] not in prev]
    k = min(len(pending), len(zones)-len(prev))
    queue = len(pending)-k
    for row in rows:
        row["waiting_cost"] = 0
    if not k or not queue:
        return
    cutoff = sorted((r["W"] for r in pending), reverse=True)[k-1]
    share = (k-sum(r["W"] > cutoff for r in pending))/sum(r["W"] == cutoff for r in pending)
    end = min(horizon, 59-tick)
    hs = np.arange(1, end+1)
    curves = []
    included = []
    for r in rows:
        pid = r["pid"]
        spent = tick-admitted[pid] if pid in prev else 0
        if mode == "v2":
            release = np.asarray([forecast.release_probability(r["zone"], r["scores_seen"], spent, int(h)) for h in hs])
        else:
            release = conditional_release(knots, r[mode+"_cdf"], spent, hs)
        curves.append(release)
        included.append(1. if pid in prev or r["W"] > cutoff else share if r["W"] == cutoff else 0.)
    releases = np.asarray(curves)
    expected_freed = np.asarray(included) @ releases
    demand = queue+np.asarray([arrival_mean(arrivals, len(zones), int(h), forecast) for h in hs])
    weight = np.maximum(0., 1.-expected_freed/demand)
    burdens = (1.-releases) @ weight
    for row, burden in zip(rows, burdens):
        if row["pid"] not in prev:
            age = age_weight*min(row["wait_steps"], 24)*(1.+.1*row["score"])
            row["waiting_cost"] = round(100*(float(burden)-age))


class ClinicalRosterPolicy(RosterPolicy):
    """The established roster/frontier constraints with interchangeable LOS inputs."""
    def __init__(self, config, pressure, design, forecast, prior_forecast, seed, knots):
        super().__init__(config, pressure, design, forecast, prior_forecast, seed)
        self.knots = knots

    def decide(self, rows, zones, prev, M, admitted, tick, arrivals):
        start = perf_counter()
        cfg = replace(self.config, horizon=min(self.config.horizon, max(0, 59-tick)))
        seed = (self.seed*1000003+tick*9176+479)%2**32
        points, guard = generate_candidates(rows, zones, prev, M, self.pressure,
                                            self.total_occupied, self.total_regret, seed=seed, variants=0)
        reference = points[0]
        anchor_rows = [dict(r) for r in rows]
        if cfg.anchor == "prior":
            legacy_waiting_cost(anchor_rows, prev, admitted, tick, self.prior_forecast, zones, arrivals)
        else:
            clinical_admission_cost(anchor_rows, zones, prev, admitted, tick, arrivals, self.forecast,
                                    self.knots, mode=cfg.anchor, horizon=cfg.cost_horizon,
                                    age_weight=cfg.age_weight)
        anchor = cost_candidate(waiting_policy(self.pressure, self.total_occupied, self.total_regret,
                                               self.total_low_admitted, self.total_score_loss),
                                anchor_rows, zones, prev, M)
        roster = set(anchor["assignment"])
        newcomers = roster-set(prev)
        by_id = {r["pid"]:r for r in rows}
        severe_ref = {p for p in set(reference["assignment"])-set(prev) if severe(by_id[p])}
        if {p for p in newcomers if severe(by_id[p])} != severe_ref:
            raise AssertionError("Severe roster differs from reference")
        candidates = [anchor]
        seen = {tuple(sorted(anchor["assignment"].items()))}

        def add(plan, path, base):
            key = tuple(sorted(plan.items()))
            if key in seen:
                return
            f = check_assignment(rows, zones, prev, M, plan)
            if set(plan) != roster or f[1] != guard["priority_optimum"]-100*anchor["score_loss"]:
                raise AssertionError("Candidate changes the certified roster")
            if (f[5], f[4]) != (base["R"], base["D"]):
                raise AssertionError("Fixed-roster flow changes certified values")
            e = max(0, f[4]-guard["minimum_mismatch"])
            if e > guard["allowance"] or self.total_regret+e > guard["cumulative_limit"]:
                raise AssertionError("Mismatch budget exceeded")
            exposure = sum(max(1, by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b], 0))
                           for p,b in plan.items() if by_id[p]["zone"] != zones[b])
            candidates.append(dict(assignment=plan, R=f[5], D=f[4], H=exposure, regret=e, path=path,
                                   score_loss=anchor["score_loss"], n_low=anchor["n_low"]))
            seen.add(key)

        if cfg.horizon and cfg.variants:
            rng = Random(seed)
            for point in points:
                if set(point["assignment"]) == roster:
                    add(point["assignment"], "strict_fixed_roster", point)
                    for plan in _variants(by_id, zones, prev, newcomers, newcomers, len(newcomers),
                                          point, cfg.variants, rng):
                        add(plan, "strict_fixed_roster_flow", point)
            for plan in _variants(by_id, zones, prev, newcomers, newcomers, len(newcomers),
                                  anchor, cfg.variants, rng):
                add(plan, "anchor_fixed_roster_flow", anchor)

        def evaluate(choices, count, draw_seed):
            worlds = clinical_paths(rows, prev, admitted, tick, arrivals, cfg.horizon, count, draw_seed,
                                    self.forecast, self.knots, cfg.forecast_mode, beds=len(zones))
            return [mean_value([rollout(c, guard, rows, zones, prev, admitted, tick, M, self.pressure,
                                        self.design, path, cfg, self.total_regret, self.total_low_admitted,
                                        self.total_score_loss, self.prior_forecast, arrivals) for path in worlds])
                    for c in choices]

        values = []
        confirmation = None
        proposed = selected = 0
        if len(candidates) > 1 and cfg.horizon:
            values = evaluate(candidates, cfg.samples, seed)
            best = rank_value(values[0], cfg)
            for i,v in enumerate(values[1:], 1):
                key = rank_value(v, cfg)
                if safeguarded(v, values[0]) and key < best:
                    selected, best = i, key
            proposed = selected
            if proposed and cfg.validation_samples:
                confirmation = evaluate([anchor, candidates[proposed]], cfg.validation_samples,
                                        (seed+1357913579)%2**32)
                if not safeguarded(confirmation[1], confirmation[0]) or rank_value(confirmation[1], cfg) >= rank_value(confirmation[0], cfg):
                    selected = 0
        c = candidates[selected]
        self.total_occupied = guard["cumulative_occupied"]
        self.total_regret += c["regret"]
        self.total_low_admitted += c["n_low"]
        self.total_score_loss += c["score_loss"]
        if self.total_regret > guard["cumulative_limit"] or self.total_score_loss > self.total_low_admitted*25//100:
            raise AssertionError("Cumulative budget exceeded")
        self.last_audit = dict(**guard, regret=c["regret"], cumulative_regret=self.total_regret,
                               forecast_cost=c["H"], ref_D=reference["D"], ref_R=reference["R"],
                               ref_regret=reference["regret"], credit=self.total_occupied-100*self.total_regret,
                               raw_loss_score=c["score_loss"], total_score_loss=self.total_score_loss,
                               n_low_ref=c["n_low"], total_low_admitted=self.total_low_admitted,
                               cumulative_loss_limit=self.total_low_admitted*25//100, flexible=True,
                               anchor_D=anchor["D"], anchor_R=anchor["R"], anchor_score_loss=anchor["score_loss"],
                               anchor_admissions=sorted(newcomers), anchor_audit=anchor["flex_audit"], candidate_path=c["path"])
        self.last_stats = dict(candidates=len(candidates), chosen=selected, proposed=proposed,
                               changed=c["assignment"] != anchor["assignment"],
                               changed_vs_strict=c["assignment"] != reference["assignment"],
                               budget_changed=c["regret"] != reference["regret"], forecast_evaluated=bool(values),
                               validation_checked=confirmation is not None,
                               validation_rejected=bool(proposed and not selected), effective_horizon=cfg.horizon,
                               expected_reference=values[0] if values else None,
                               expected_proposed=values[proposed] if values else None,
                               expected_chosen=values[selected] if values else None,
                               validation_reference=confirmation[0] if confirmation else None,
                               validation_candidate=confirmation[1] if confirmation else None,
                               duration_seconds=perf_counter()-start)
        return c["assignment"]
