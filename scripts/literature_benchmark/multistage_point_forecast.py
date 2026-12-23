"""Point-input amendment for the deterministic anticipatory ICU adapter.

Use the already frozen four-cohort donor model. A patient's LOS is the
rounded mean *total* duration given the visible score prefix, preferred
zone and survival through time already spent in ICU. Future scores persist
at the latest visible value. There is no resampling of any known patient's
duration. Future request counts use rounded cumulative posterior means.
Only the unknown request mix (initial score, preference) uses seeded draws
from the training pool. No held-out profiles or future labels are read.
"""
from __future__ import annotations

import numpy as np

from multistage_forecast import (OLD_SCENARIO_LOAD_MEAN, PRIOR_PERIODS, RATE_WINDOW,
                                 SCORE_STEPS)


def _point_duration(model, zone, history, spent):
    cdf = model.conditional_cdf(zone, history, spent)
    weights = np.diff(cdf, prepend=0.0)
    return max(spent+1, round(float(np.dot(weights, model.durations))))


def point_path(rows, previous, admitted, tick, arrivals_history, H, seed, model, beds):
    """Return a single path with the same absolute-tick schema as sample_paths."""
    if H < 1 or tick < 0 or len(arrivals_history) != tick+1 or min(arrivals_history) < 0:
        raise ValueError("Invalid forecast window or arrival history")
    if beds < len(previous) or not set(previous) <= set(admitted):
        raise ValueError("Invalid incumbent history or capacity")
    ids = {r["pid"] for r in rows}
    ranks = {r["rank"] for r in rows}
    if len(ids) != len(rows) or len(ranks) != len(rows) or not set(previous) <= ids:
        raise ValueError("Invalid observed patient set")

    people = {}

    def add(pid, rank, zone, history, arrival):
        incumbent = pid in previous
        spent = tick-admitted[pid] if incumbent else 0
        if spent < 0:
            raise ValueError("Admission follows the root tick")
        d = _point_duration(model,zone,history,spent)
        people[pid] = dict(pid=pid,rank=rank,zone=zone,arrival=arrival,incumbent=incumbent,
                           scores=history+[history[-1]]*(SCORE_STEPS-len(history)),
                           service_steps=d,estimate=d)

    for r in sorted(rows,key=lambda row:(row["rank"],row["pid"])):
        history = list(r["scores_seen"])
        if (not history or r["arrival"] > tick
                or len(history) != min(SCORE_STEPS,tick-r["arrival"]+1)
                or history[0]!=r["initial_score"] or history[-1]!=r["score"]
                or not all(0 <= score <= 12 for score in history)):
            raise ValueError("Inconsistent observed score prefix")
        add(r["pid"],r["rank"],r["zone"],history,r["arrival"])

    # Use cumulative rounding so small nonzero rates are not rounded away
    # independently at every step. The mean rate uses the same prior and
    # observed arrival window as the stochastic forecasting model.
    recent = arrivals_history[-RATE_WINDOW:]
    prior = OLD_SCENARIO_LOAD_MEAN*beds/model.mean_duration
    rate = (PRIOR_PERIODS*prior + sum(recent))/(PRIOR_PERIODS+len(recent))
    rng = np.random.default_rng(seed)
    number = 0
    first_rank = max(ranks,default=0)+1
    for ahead in range(1,H+1):
        while number < round(ahead*rate):
            donor = int(rng.integers(len(model.durations)))
            pid = f"F{tick+ahead:04d}_{number:05d}"
            while pid in people:
                pid = "_"+pid
            add(pid,first_rank+number,str(model.zones[donor]),
                [int(model.scores[donor,0])],tick+ahead)
            number += 1
    return dict(patients=people,initial=dict(previous),root_tick=tick,horizon=tick+H+1,
                admitted={p:admitted[p] for p in previous},step_hours=2)
