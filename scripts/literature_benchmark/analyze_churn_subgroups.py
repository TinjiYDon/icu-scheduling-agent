"""Post-confirmation, exploratory movement and matching by current score."""
import hashlib
import json
from collections import Counter
from pathlib import Path
from statistics import mean

import numpy as np

from evaluation import score_at, scenario_digest


OUT = Path(__file__).resolve().parents[3] / "output/icu_churn_refinement"
METHODS = ("clinical_locked_48", "risk_face_all")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def trajectory(scenario, trace):
    previous = dict(scenario["initial"])
    zones = scenario["zones"]
    result = {label: Counter() for label in ("current_high", "current_lower")}
    for step in trace:
        assignment = step["assignment"]
        old = {p: b for p, b in previous.items() if p not in step["departures"]}
        for p, bed in assignment.items():
            patient = scenario["patients"][p]
            group = "current_high" if score_at(patient, step["t"]) >= 4 else "current_lower"
            counters = result[group]
            matched = zones[str(bed)] == patient["zone"]
            counters["occupied_person_periods"] += 1
            counters["matched_person_periods"] += int(matched)
            if p in old and old[p] != bed:
                counters["moves"] += 1
                counters["moves_to_preferred"] += int(matched)
                counters["moves_from_preferred"] += int(zones[str(old[p])] == patient["zone"])
        previous = assignment
    return result


def main():
    path = OUT / "confirmation.json"
    validation = json.loads((OUT / "confirmation_validation.json").read_bytes())
    assert validation["status"] == "passed" and validation["result_sha256"] == digest(path)
    data = json.loads(path.read_bytes())
    scenarios = {record["id"]: record["scenario"] for record in data["scenarios"]}
    for record in data["scenarios"]:
        s = record["scenario"]
        assert scenario_digest(dict(s, zones={int(b): g for b, g in s["zones"].items()})) == record["sha256"]
    surge = {sid: s for sid, s in scenarios.items() if s["level"] == "surge"}
    lookup = {(r["scenario"], r["method"]): trajectory(surge[r["scenario"]], r["trace"])
              for r in data["runs"] if r["scenario"] in surge and r["method"] in METHODS}
    seeds = sorted({s["seed"] for s in surge.values()})
    draws = np.random.default_rng(20261222).integers(0, len(seeds), size=(50000, len(seeds)))
    scopes = {}
    for group in ("current_high", "current_lower"):
        totals = {n: sum((lookup[sid, n][group] for sid in surge), Counter()) for n in METHODS}

        def value(counter, metric):
            if metric == "moves_per_100_patient_days":
                return 1200 * counter["moves"] / counter["occupied_person_periods"]
            return 100 * counter["matched_person_periods"] / counter["occupied_person_periods"]

        comparisons = {}
        for metric in ("moves_per_100_patient_days", "matching_percentage"):
            a, b = [np.asarray([mean(value(lookup[sid, n][group], metric) for sid, s in surge.items() if s["seed"] == seed)
                                for seed in seeds]) for n in METHODS]
            difference = b - a
            samples = difference[draws].mean(axis=1)
            comparisons[metric] = dict(reference_mean=float(a.mean()), candidate_mean=float(b.mean()),
                                       difference=float(difference.mean()),
                                       ci95=np.quantile(samples, [.025, .975]).tolist())
        scopes[group] = dict(totals=totals, comparisons=comparisons)
    result = dict(status="exploratory", source_sha256=digest(path), scenarios=len(surge),
                  seed_clusters=len(seeds), bootstrap_draws=len(draws),
                  grouping="Current three-component score >=4 vs <4 at each period; not initial-score strata.",
                  measures=scopes)
    (OUT / "subgroup_diagnostic.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
