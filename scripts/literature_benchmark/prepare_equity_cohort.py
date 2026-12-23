"""Extract and seal the independent tenth h24 cohort for equity refinement."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import time
import zipfile

import prepare_churn_cohort as churn
import prepare_los_cohorts as los


OUTPUT = los.base.ROOT / "output/icu_equity_refinement"
CANDIDATE_OFFSET = churn.CANDIDATE_OFFSET + churn.CANDIDATE_COUNT
CANDIDATE_COUNT = 3000
PREFIX = "EQ"


def verify_prior():
    los_audit, los_hash, feature_keys, _ = churn.verify_prior()
    audit_bytes = (churn.OUTPUT / "cohort_audit.json").read_bytes()
    audit = json.loads(audit_bytes)
    assert audit["schema_version"] == 1
    assert audit["prior_los_audit_sha256"] == los_hash
    assert audit["prior_los_files"] == los_audit["files"]
    assert audit["prior_groups"] == los_audit["groups"]
    assert audit["prior_first_seven_cohort_hash_chain_verified"] is True
    assert audit["exact_eighth_reconstruction"] is True
    assert audit["disjoint_subjects"] is True
    assert audit["original_exclusions_applied"] is True
    assert audit["uses_no_post_h24_predictors"] is True
    assert audit["candidate_rank_start"] == churn.CANDIDATE_OFFSET + 1
    assert audit["candidate_rank_end"] == CANDIDATE_OFFSET
    assert audit["candidate_count"] == churn.CANDIDATE_COUNT
    assert audit["complete"] + audit["incomplete"] == audit["candidate_count"]
    assert audit["profile_id_prefix"] == churn.PREFIX
    for key in ("source_archive", "source_members", "exclusions", "selection", "clinical_hours",
                "lab_items", "vital_items", "feature_cutoff", "duration_label", "clinical_scores"):
        assert audit[key] == los_audit[key]
    for key, value in los_audit["selection_counts"].items():
        if key != "candidate_distinct_subjects":
            assert audit["selection_counts"][key] == value

    raw = (churn.OUTPUT / "sealed_test_profiles.json").read_bytes()
    assert churn.digest(raw) == audit["files"]["sealed_test_profiles"]["sha256"]
    payload = json.loads(raw)
    metadata, profiles = payload["metadata"], payload["profiles"]
    assert metadata["split"] == "sealed_test_profiles"
    assert metadata["clinical_hours"] == audit["clinical_hours"]
    assert metadata["feature_keys"] == feature_keys and len(feature_keys) == 113
    assert len(profiles) == metadata["profiles"] == audit["complete"] == audit["files"]["sealed_test_profiles"]["count"]
    coverage = Counter()
    for index, profile in enumerate(profiles, 1):
        assert profile["profile_id"] == f"{churn.PREFIX}{index:04d}"
        assert set(profile) == {"profile_id", "zone", "scores", "residual_hours", "features"}
        assert sorted(profile["features"]) == feature_keys
        coverage.update(key for key, value in profile["features"].items() if value is not None)
    assert {key: coverage[key] for key in feature_keys} == metadata["feature_nonmissing_counts"]
    for name in ("train_profiles", "dev_profiles", "sealed_test_profiles"):
        prior = json.loads((los.OUTPUT / f"{name}.json").read_bytes())
        assert all(not profile["profile_id"].startswith(PREFIX) for profile in prior["profiles"])
    assert not churn.PREFIX.startswith(PREFIX)
    return audit, churn.digest(audit_bytes), feature_keys, payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=los.base.ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    prior_outputs = {los.OUTPUT.resolve(), churn.OUTPUT.resolve(), *(path.parent.resolve() for path in los.PRIOR)}
    assert args.output.resolve() not in prior_outputs, "All previous cohorts are immutable."
    started = time.monotonic()
    audit, audit_hash, feature_keys, previous_test = verify_prior()
    excluded, exclusions = los.base.excluded_subjects()
    assert exclusions == audit["exclusions"] and len(excluded) == 202
    assert args.archive.name == audit["source_archive"]
    assert list(los.base.HOURS) == audit["clinical_hours"]
    stats = Counter()
    with zipfile.ZipFile(args.archive) as archive:
        sources = {name: los.base.member(archive, "/" + info["member"].split("/", 1)[1])
                   for name, info in audit["source_members"].items()}
        source_metadata = {name: los.base.source_metadata(info) for name, info in sources.items()}
        assert source_metadata == audit["source_members"]
        stays = los.base.choose_stays(archive, sources["icustays"], excluded,
                                    CANDIDATE_OFFSET + CANDIDATE_COUNT, stats)
        assert len(stays) == CANDIDATE_OFFSET + CANDIDATE_COUNT
        assert all(stats[key] == value for key, value in audit["selection_counts"].items()
                   if key != "candidate_distinct_subjects")
        ordered = list(stays)
        assert ordered == sorted(ordered)
        previous_candidates = set(ordered[:CANDIDATE_OFFSET])
        ninth = {subject: stays[subject] for subject in ordered[churn.CANDIDATE_OFFSET:CANDIDATE_OFFSET]}
        tenth = {subject: stays[subject] for subject in ordered[CANDIDATE_OFFSET:]}
        assert not set(tenth) & (previous_candidates | excluded)
        assert len(ninth) == churn.CANDIDATE_COUNT and len(tenth) == CANDIDATE_COUNT
        measured = {**ninth, **tenth}
        print("Verified prior checksums and candidate frame; extracting groups 9 and 10", flush=True)
        demo = los.read_demographics(archive, sources["patients"], sources["admissions"], measured)
        events, labs, lab_scan = los.scan_measurements(archive, sources["labevents"], measured)
        _, vitals, vital_scan = los.scan_measurements(archive, sources["chartevents"], measured, vital=True)

    reconstructed, ninth_subjects, _, coverage9 = churn.reconstruct(
        ninth, events, demo, labs, vitals, excluded, churn.PREFIX, feature_keys)
    assert reconstructed == previous_test["profiles"], "Ninth cohort failed exact reconstruction"
    assert coverage9 == previous_test["metadata"]["feature_nonmissing_counts"]
    print(f"Exact reconstruction of ninth cohort ({len(reconstructed)} profiles) verified", flush=True)
    profiles, subjects, profile_stats, coverage = churn.reconstruct(
        tenth, events, demo, labs, vitals, excluded, PREFIX, feature_keys)
    assert not subjects & (previous_candidates | excluded | ninth_subjects)
    path = args.output / "sealed_test_profiles.json"
    split_metadata = {"split": "sealed_test_profiles", "profiles": len(profiles),
                      "feature_nonmissing_counts": coverage, "feature_keys": feature_keys,
                      "clinical_hours": list(los.base.HOURS)}
    payload = {"metadata": split_metadata, "profiles": profiles}
    los.write_json(path, payload)
    assert json.loads(path.read_bytes()) == payload
    new_audit = {
        "schema_version": 1, "source_archive": args.archive.name,
        "source_members": source_metadata, "exclusions": exclusions,
        "source_verification": "ZIP directory CRC32 and sizes matched preceding extraction; large gzip streams read only through subject prefix boundary.",
        "selection": audit["selection"], "clinical_hours": audit["clinical_hours"],
        "prior_los_audit_sha256": audit["prior_los_audit_sha256"],
        "prior_los_files": audit["prior_los_files"], "prior_groups": audit["prior_groups"],
        "prior_churn_audit_sha256": audit_hash, "prior_churn_files": audit["files"],
        "prior_first_seven_cohort_hash_chain_verified": True,
        "exact_eighth_reconstruction_verified_from_prior_audit": True,
        "exact_ninth_reconstruction": True, "ninth_profiles_reconstructed": len(reconstructed),
        "candidate_rank_start": CANDIDATE_OFFSET + 1,
        "candidate_rank_end": CANDIDATE_OFFSET + CANDIDATE_COUNT,
        "candidate_count": CANDIDATE_COUNT, "complete": len(profiles),
        "incomplete": CANDIDATE_COUNT - len(profiles), "profile_id_prefix": PREFIX,
        "selection_counts": dict(stats), "profile_statistics": profile_stats,
        "lab_scan": lab_scan, "vital_scan": vital_scan,
        "lab_items": audit["lab_items"], "vital_items": audit["vital_items"],
        "feature_cutoff": audit["feature_cutoff"], "duration_label": audit["duration_label"],
        "clinical_scores": audit["clinical_scores"], "disjoint_subjects": True,
        "original_exclusions_applied": True, "uses_no_post_h24_predictors": True,
        "files": {"sealed_test_profiles": {"sha256": churn.digest(path.read_bytes()), "count": len(profiles)}},
        "elapsed_seconds": round(time.monotonic() - started, 2),
    }
    los.write_json(args.output / "cohort_audit.json", new_audit)
    print(f"Sealed tenth cohort: {len(profiles)} complete, {CANDIDATE_COUNT - len(profiles)} incomplete; "
          f"113 features; elapsed {new_audit['elapsed_seconds']} s", flush=True)


if __name__ == "__main__":
    main()
