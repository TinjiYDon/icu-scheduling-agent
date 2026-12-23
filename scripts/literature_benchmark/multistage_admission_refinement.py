"""Deterministic first-round congestion cost for the bounded waiting solver.

Use with WaitingPolicy(loss_limit=1, loss_budget_bp=2500, age_guard_steps=6).
That solver retains the severe roster and enforces score, movement and mismatch
limits. This feature builder only supplies additive integer admission costs.
"""
from functools import lru_cache
from math import fsum, isfinite

from multistage_forecast_v2 import PERIODS, arrival_mean


@lru_cache(maxsize=32768)
def _curve(model, zone, history, spent, horizon):
    return tuple(model.release_probability(zone, history, spent, h)
                 for h in range(1, horizon+1))


def apply_admission_cost(rows, zones, prev, admitted, tick, arrivals, forecast,
                         *, horizon=24, age_weight=.10):
    """Set waiting_cost in-place. All inputs are observations through tick.

    Evaluate every two-hour checkpoint. The demand and release expectations
    are model-based. The ratio is a congestion proxy, not a queue probability.
    Reference ties receive fractional admission mass, so demand weights are
    common to all candidate plans and do not depend on future reassignments.
    """
    beds = len(zones)
    if (not 0 <= tick < PERIODS or len(arrivals) != tick+1 or min(arrivals) < 0
            or horizon < 1 or not isfinite(age_weight) or age_weight < 0
            or beds < len(prev) or not set(prev) <= set(admitted)):
        raise ValueError("Invalid observation window, capacity or costs")
    ids = {r["pid"] for r in rows}
    if len(ids) != len(rows) or not set(prev) <= ids:
        raise ValueError("Invalid root patient set")
    for r in rows:
        r["waiting_cost"] = 0
    pending = [r for r in rows if r["pid"] not in prev]
    k = min(len(pending), beds-len(prev))
    queue = len(pending)-k
    end = min(horizon, PERIODS-1-tick)
    info = dict(k=k, queue=queue, horizons=[], expected_arrivals=[], expected_releases=[], weights=[])
    if not (k and queue):
        return info

    cutoff = sorted((r["W"] for r in pending), reverse=True)[k-1]
    share = (k-sum(r["W"] > cutoff for r in pending))/sum(r["W"] == cutoff for r in pending)
    curves, included = {}, []
    for r in rows:
        p = r["pid"]
        spent = tick-admitted[p] if p in prev else 0
        hist = tuple(r["scores_seen"])
        if (not 0 <= r["arrival"] <= tick or not 0 <= spent <= tick-r["arrival"]
                or len(hist) != min(7, tick-r["arrival"]+1) or hist[-1] != r["score"]
                or hist[0] != r["initial_score"]):
            raise ValueError("Inconsistent visible admission time or score prefix")
        curve = curves[p] = _curve(forecast, r["zone"], hist, spent, end)
        prob = 1. if p in prev or r["W"] > cutoff else share if r["W"] == cutoff else 0.
        if prob:
            included.append((prob, curve))
    for j in range(end):
        release = fsum(prob*curve[j] for prob, curve in included)
        new = arrival_mean(arrivals, beds, j+1, forecast)
        weight = max(0., 1. - release/(queue+new))
        info["horizons"].append(j+1)
        info["expected_arrivals"].append(new)
        info["expected_releases"].append(release)
        info["weights"].append(weight)
    for r in pending:
        occupancy = fsum(w*(1.-p) for w, p in zip(info["weights"], curves[r["pid"]]))
        age = age_weight * min(r["wait_steps"], 24) * (1.+.1*r["score"])
        r["waiting_cost"] = round(100*(occupancy-age))
    return info
