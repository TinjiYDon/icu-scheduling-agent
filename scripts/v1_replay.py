"""Run one frozen V1 experiment or replay its saved assignments, read-only.

The CLI is a process boundary for the research scripts' top-level imports.
Only the resulting presentation data goes to stdout.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import redirect_stdout
import gzip
import json
from math import isclose
from pathlib import Path
import sys


METRICS = (
    "moves_per_100_patient_days", "matching_rate", "weighted_wait_h_per_applicant",
    "moves", "moved_patients", "repeat_moves", "occupied_patient_h", "mismatch_patient_h",
    "admission_matching_rate", "admitted_count", "admission_rate", "pending_at_end",
    "occupancy", "mean_wait_h", "p90_wait_h", "max_wait_h", "wait_patient_h",
    "high_mean_wait_h", "high_6h_rate", "loss", "violations", "fallback_count",
    "inner_fallback", "mean_decision_ms", "total_decision_s",
)
STATS = (
    "regret", "raw_loss_score", "cumulative_limit", "cumulative_regret",
    "total_score_loss", "cumulative_loss_limit", "validation_checked",
    "validation_rejected", "proactive_accepted", "candidates", "status",
    "objective", "bound", "fallback", "solver_seconds", "cap",
)


def _read_archive(data, row, method, digest):
    """Resolve only a grid-selected record and authenticate its saved trace."""
    label = data.sid(row)
    with (data.OUT / (row["block"] + ".jsonl")).open(encoding="utf-8") as source:
        record, = (r for r in map(json.loads, source)
                   if r["id"] == label and r["method"] == method)
    path = data.OUT / "traces" / f"{label}_{method}.gz"
    if record["digest"] != digest or any(record[k] != v for k, v in row.items()):
        raise ValueError("V1 scenario differs from its archive")
    if data.sha(path) != record["trace"]:
        raise ValueError("V1 trace checksum failed")
    return json.loads(gzip.decompress(path.read_bytes())), record["metrics"]


def _rebuild(scenario, saved):
    """Let the original simulator reconstruct all event clocks and check each action."""
    from evaluation import simulate

    actions = iter(saved)

    def recorded_action(rows, zones, previous, move_budget):
        return next(actions)["a"]

    result = simulate(scenario, recorded_action, scenario["move_budget"], 4)
    for step, record in zip(result["trace"], saved, strict=True):
        if step["f"] != record["f"]:
            raise ValueError("V1 step objective mismatch")
        step.update(runtime_seconds=record["s"], solver_stats=record["audit"])
    return result


def _forecast(model, shares, history, zones, knots, occupants, horizon):
    """Display expectations per future tick, conditional on this post-action census.

    Future applicants draw a uniform training donor in sample_paths. Releases
    count only current occupants and are attributed to their current bed zone.
    Neither realized service durations nor future events are inputs.
    """
    from clinical_los_policy import conditional_release
    from multistage_forecast_v2 import arrival_mean

    if not horizon:
        return []
    periods = range(1, horizon + 1)
    releases = [dict.fromkeys(shares, 0.0) for _ in periods]
    for bed, cdf, age in occupants:
        prior = 0.0
        for counts, cumulative in zip(releases, conditional_release(knots, cdf, age, periods)):
            counts[zones[bed]] += float(cumulative) - prior
            prior = float(cumulative)
    result = []
    prior = 0.0
    for h, counts in enumerate(releases, 1):
        cumulative = arrival_mean(history, len(zones), h, model)
        arrivals = {z: (cumulative - prior) * p for z, p in shares.items()}
        result.append(dict(h=h, arrivals=arrivals, releases=counts))
        prior = cumulative
    return result


def _beds(assignment):
    return {pid: str(bed) for pid, bed in assignment.items()}


def _frames(scenario, trace, model):
    from evaluation import score_at

    zones, people = scenario["zones"], scenario["patients"]
    donors = Counter(model.zones)
    shares = {z: donors[z] / len(model.zones) for z in sorted(set(zones.values()))}
    previous = scenario["initial"]
    admitted = dict.fromkeys(previous, 0)
    frames, history, queue = [], [], set()
    for step in trace:
        t, assigned = step["t"], step["assignment"]
        arrivals = sorted(p for p, r in people.items() if not r["incumbent"] and r["arrival"] == t)
        history.append(len(arrivals))
        queue.update(arrivals)
        queue.difference_update(step["new"])
        admitted.update(dict.fromkeys(step["new"], t))
        moves = sorted(p for p in previous.keys() & assigned.keys() if previous[p] != assigned[p])
        patients = {}
        for p in sorted(assigned.keys() | queue):
            r = people[p]
            patients[p] = dict(zone=r["zone"], score=score_at(r, t),
                               arrival=r["arrival"], initial_score=r["scores"][0])
        audit = (step.get("guard") or {}) | (step.get("solver_stats") or {})
        stats = {k: audit[k] for k in STATS if k in audit}
        stats.update(runtime_seconds=step["runtime_seconds"], priority_loss=step["priority_loss"])
        occupants = ((bed, people[p]["clinical_cdf"], t - admitted[p]) for p, bed in assigned.items())
        forecast = _forecast(model, shares, history, zones, scenario["los_knots"], occupants,
                             min(3, scenario["horizon"] - t - 1))
        frames.append(dict(t=t, assignment=_beds(assigned), arrivals=arrivals,
                           departures=step["departures"], admissions=step["new"], moves=moves,
                           waiting=sorted(queue), patients=patients, stats=stats, forecast=forecast))
        previous = assigned
    return frames


def replay(label, method, archive=False):
    import paper_data as data
    import paper_lock
    import paper_run as run

    if sys.flags.optimize:
        raise ValueError("V1 validation requires Python assertions")
    paper_lock.verify()
    row = next((r for r in data.grid() if r["block"] in ("main", "replication")
                and data.sid(r) == label), None)
    if row is None or method not in run.BASE + run.EXTERNAL:
        raise ValueError("Unknown V1 scenario or method")
    scenario = data.scene(row, data.loadpool(row["pool"]))
    digest = data.scenario_digest(scenario)
    saved, reference = _read_archive(data, row, method, digest)
    run.init()
    result = _rebuild(scenario, saved) if archive else run.trajectory(method, scenario)
    if data.scenario_digest(scenario) != digest:
        raise ValueError("Scenario mutated by policy")
    metrics = run.validate(scenario, result)
    trace = result["trace"]
    matched = [step["assignment"] for step in trace] == [record["a"] for record in saved]
    if archive:
        for key in METRICS:
            x, y = metrics[key], reference[key]
            if x != y and (x is None or y is None or not isclose(x, y, rel_tol=1e-10, abs_tol=1e-10)):
                raise ValueError("V1 archived metric mismatch")
    return dict(scenario=label, method=method, mode="archive" if archive else "solve",
                archive_match=matched, beds=len(scenario["zones"]), step_hours=scenario["step_hours"],
                zones={str(b): z for b, z in scenario["zones"].items()}, initial=_beds(scenario["initial"]),
                move_budget=scenario["move_budget"], application_count=scenario["application_count"],
                forecast_basis="per_step_after_assignment", frames=_frames(scenario, trace, run.ref.MODEL),
                metrics={k: metrics[k] for k in METRICS})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--method", required=True)
    parser.add_argument("--archive", action="store_true", help="Use verified archived actions without solving")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().with_name("literature_benchmark")))
    with redirect_stdout(sys.stderr):
        result = replay(args.scenario, args.method, args.archive)
        from paper_data import js
        payload = json.dumps(result, default=js, allow_nan=False, separators=(",", ":"))
    print(payload)


if __name__ == "__main__":
    main()
