"""Reconstruct the fourteenth cohort and its authenticated reference decisions for development."""
import json
from pathlib import Path
from collections import Counter

from recourse_archive import ROOT, load, sha
from run_joint_confirmation import read, scenarios
from run_joint_online import DESIGN
from run_stability_benchmark import make_scenario
from evaluation import scenario_digest

OUT = ROOT / "icu_ward_competition"
PRIOR = ROOT / "icu_joint_windows"
HERE = Path(__file__).parent


def development():
    summary = load(PRIOR / "independent_summary.json")
    assert summary["validation"] == "passed"
    assert sha(PRIOR / "confirmation.jsonl") == summary["sources"]["confirmation.jsonl"]
    header, rows = read(PRIOR / "confirmation.jsonl")
    cache = OUT / "development_cdf.json"
    if not cache.exists():
        _, _, items = scenarios()
        predictions = {}
        for item in items:
            s = item["scenario"]
            for patient in s["patients"].values():
                predictions[patient["profile_id"]] = [patient["clinical_cdf"], patient["score_cdf"]]
        OUT.mkdir(exist_ok=True)
        with cache.open("x") as stream:
            json.dump(dict(knots=s["los_knots"],predictions=predictions), stream)
    estimates = load(cache)
    pool = load(PRIOR / "independent" / "sealed_test_profiles.json")["profiles"]
    for sid in sorted(rows):
        row = rows[sid]
        s = make_scenario(pool, DESIGN, seed=row["seed"], beds=int(sid.split("-")[1]),
                          level="surge", layout=row["layout"])
        s["los_knots"] = estimates["knots"]
        for patient in s["patients"].values():
            patient["clinical_cdf"],patient["score_cdf"] = estimates["predictions"][patient["profile_id"]]
        assert scenario_digest(s) == row["scenario_sha256"] == header["inputs"][sid]
        yield sid,s,row["reference"]


if __name__ == "__main__":
    for layout in ("equal","proportional"):
        counts = Counter()
        for sid,s,ref in development():
            if s["layout"] != layout:
                continue
            z = s["zones"]
            old = s["initial"]
            for t,x in enumerate(ref):
                for p,b in x.items():
                    target = s["patients"][p]["zone"]
                    if p in old and old[p]!=b:
                        counts["return" if z[b]==target else "lateral"]+=1
                        if z[b]!=target:
                            counts["origin_"+z[old[p]]]+=1
                            counts["early" if t<15 else "late"]+=1
                            counts["destination_"+z[b]]+=1
                old=x
        print(layout,dict(counts),flush=True)

