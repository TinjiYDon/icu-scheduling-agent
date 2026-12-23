"""Frozen seventh-cohort forecast diagnostics, independent of policy ranking.

The development gate is checked locally before any read of the held-out
cohort or confirmation results. Do not call either runner's freeze() here:
those routines also hash the sealed cohort.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

import diagnose_multistage_forecast_v2 as dev
import multistage_forecast_v2 as v2
import run_multistage_roster as roster
from run_waiting_optimization import load, restore, sha


FIRST = roster.first.OUT
OUT = roster.OUT
OUTPUT = OUT / "forecast_confirmation.json"


def require(test, message):
    if not test:
        raise ValueError(message)


def check_selection():
    """Authenticate both development stages without touching any test input."""
    selected = load(OUT / "selection.json")
    audit = load(OUT / "development_validation.json")
    gate = dict(protocol_sha256=sha(OUT / "protocol.json"),
                selection_sha256=sha(OUT / "selection.json"),
                result_sha256=sha(OUT / "development.json"),
                audit_sha256=sha(OUT / "development_validation.json"))
    require(audit["status"] == "passed"
            and audit["result_sha256"] == gate["result_sha256"]
            and audit["protocol_sha256"] == gate["protocol_sha256"]
            and audit["selection_recomputed"] == selected
            and selected["chosen"] in selected["candidates"],
            "The final development selection is absent, stale or unverified")
    plan = load(OUT / "protocol.json")
    first = load(FIRST / "protocol.json")
    previous = load(FIRST / "development_validation.json")
    require(plan["first_protocol"] == sha(FIRST / "protocol.json")
            and plan["first_selection"] == sha(FIRST / "selection.json")
            and plan["first_development"] == sha(FIRST / "development.json")
            and previous["status"] == "passed"
            and previous["result_sha256"] == plan["first_development"]
            and previous["selection_recomputed"] == load(FIRST / "selection.json")
            and plan["stages"] == first["stages"]
            and plan["sealed_cohort"] == first["sealed_heldout_sha256"],
            "The two development protocols or their sealed input references disagree")
    for protocol in (first, plan):
        for name, fingerprint in protocol["source_sha256"].items():
            require(sha(Path(__file__).with_name(name)) == fingerprint, f"Changed experiment source {name}")
    require(sha(dev.OUTPUT) == first["forecast_diagnostic_sha256"],
            "Development forecasting diagnostics changed")
    prior = load(dev.OUTPUT)
    for name, fingerprint in prior["code_sha256"].items():
        require(sha(Path(__file__).with_name(name)) == fingerprint, f"Changed diagnostic source {name}")
    return selected, gate, plan, first, prior


def run():
    selected, gate, plan, first, prior = check_selection()
    model = v2.load_training_forecast_v2()
    require(model.training == prior["training"] == first["training"], "Training provenance mismatch")
    # Only complete formal results can be used. Never substitute a checkpoint,
    # a provisional selection, the development scenes or a sensitivity set.
    path = OUT / "confirmation.json"
    formal_sha = sha(path)
    formal = load(path)
    manifest = formal["manifest"]
    require(formal["stage"] == "confirmation"
            and manifest["protocol_sha256"] == gate["protocol_sha256"]
            and manifest["selection_sha256"] == gate["selection_sha256"]
            and manifest["source_sha256"] == plan["source_sha256"]
            and formal["methods"] == manifest["methods"] == list(roster.methods_for("confirmation"))
            and selected["chosen"] in formal["methods"]
            and len(formal["scenarios"]) == len(manifest["scenarios"]) == 192,
            "Formal scenarios or selection fingerprint differ")
    cohort_bytes = roster.first.TEST.read_bytes()
    require(dev._sha(cohort_bytes) == plan["sealed_cohort"], "Sealed clinical cohort changed")
    cohort = json.loads(cohort_bytes)
    profiles = cohort["profiles"]
    expected_prior = [x["sha256"] for x in model.training["cohorts"]]
    expected_prior.extend([prior["fifth"]["sha256"], prior["sixth"]["sha256"]])
    require([x["sha256"] for x in cohort["metadata"]["prior_cohorts"]] == expected_prior
            and all(cohort["metadata"]["validation"].values())
            and len({p["profile_id"] for p in profiles}) == len(profiles) > 0,
            "Seventh-cohort provenance or validation differs")
    # Verify both the stored scenario payload and the design-based regeneration.
    restore(formal)
    expected = {r["id"]: r["sha256"] for r in
                roster.first.records_for(profiles, first["design"], "confirmation")}
    require(expected == manifest["scenarios"] == {r["id"]: r["sha256"] for r in formal["scenarios"]},
            "Formal scenario content differs from the frozen simulation")
    del formal
    # The development reader appends .json. An absolute stem selects this
    # file explicitly without changing the shared module's source directory.
    arrivals = dev.arrivals(str(path.resolve().with_suffix("")), model)
    require(arrivals["source_sha256"] == formal_sha == sha(path) and arrivals["scenarios"] == 192,
            "Arrival metrics were computed on a different file")
    seventh = dict(subjects=len(profiles), sha256=plan["sealed_cohort"], arrivals=arrivals,
                   legacy=dev.clinical(profiles, model._legacy), v2=dev.clinical(profiles, model),
                   finite_sample=dev.finite_sample(profiles, model))
    seventh["release_brier_weighted_by_at_risk"] = {
        name: float(np.average([np.mean(x["brier"]) for x in seventh[name].values()],
                               weights=[x["at_risk"] for x in seventh[name].values()]))
        for name in ("legacy", "v2")}
    require(check_selection()[1] == gate, "Selection or development evidence changed during evaluation")
    return dict(training=model.training, chosen=selected["chosen"], development_gate=gate,
                diagnostic_source_sha256=sha(Path(__file__)),
                development_diagnostics_sha256=first["forecast_diagnostic_sha256"],
                role="Held-out forecast evaluation only. No fitting, ranking or parameter selection.",
                release_horizons=prior["release_horizons"], high_score=prior["high_score"],
                arrival_phase=prior["arrival_phase"], finite_sample=prior["finite_sample"], seventh=seventh)


if __name__ == "__main__":
    result = run()
    OUTPUT.write_text(json.dumps(result, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    print(OUTPUT)
