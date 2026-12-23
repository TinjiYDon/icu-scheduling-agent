"""Extract and seal the independent twelfth h24 cohort for first-placement refinement."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import time
import zipfile

import prepare_balanced_cohort as balanced
import prepare_churn_cohort as churn
import prepare_equity_cohort as equity
import prepare_los_cohorts as los


OUTPUT = los.base.ROOT / "output/icu_placement_refinement"
CANDIDATE_OFFSET = balanced.CANDIDATE_OFFSET + balanced.CANDIDATE_COUNT
CANDIDATE_COUNT = 3000
PREFIX = "PL"

PROTOCOL_KEYS = (
    "source_archive", "source_members", "exclusions", "selection", "clinical_hours",
    "lab_items", "vital_items", "feature_cutoff", "duration_label", "clinical_scores",
)

CHAIN_KEYS = (
    "prior_los_audit_sha256", "prior_los_files", "prior_groups",
    "prior_churn_audit_sha256", "prior_churn_files",
    "prior_equity_audit_sha256", "prior_equity_files",
    "prior_first_seven_cohort_hash_chain_verified",
    "exact_eighth_reconstruction_verified_from_prior_audit",
    "exact_ninth_reconstruction_verified_from_prior_audit",
)


def read_sealed(output, expected_prefix, rules, feature_keys):
    """Validate audit seal, profiles hash, schema, ID sequence and feature coverage."""
    audit_path = output / "cohort_audit.json"
    raw_audit = audit_path.read_bytes()
    audit_hash = churn.digest(raw_audit)
    assert (output / "cohort_audit.sha256").read_text(encoding="ascii").split() == [
        audit_hash, audit_path.name]
    audit = json.loads(raw_audit)
    assert audit["schema_version"] == 1
    assert audit["profile_id_prefix"] == expected_prefix
    assert audit["complete"] + audit["incomplete"] == audit["candidate_count"]
    for key in ("disjoint_subjects", "original_exclusions_applied", "uses_no_post_h24_predictors"):
        assert audit[key] is True
    for key in PROTOCOL_KEYS:
        assert audit[key] == rules[key]
    raw = (output / "sealed_test_profiles.json").read_bytes()
    assert churn.digest(raw) == audit["files"]["sealed_test_profiles"]["sha256"]
    payload = json.loads(raw)
    metadata, profiles = payload["metadata"], payload["profiles"]
    assert metadata["split"] == "sealed_test_profiles"
    assert metadata["clinical_hours"] == audit["clinical_hours"]
    assert metadata["feature_keys"] == feature_keys and len(feature_keys) == 113
    assert len(profiles) == metadata["profiles"] == audit["complete"] == audit["files"]["sealed_test_profiles"]["count"]
    coverage = Counter()
    for index, profile in enumerate(profiles, 1):
        assert profile["profile_id"] == f"{expected_prefix}{index:04d}"
        assert set(profile) == {"profile_id", "zone", "scores", "residual_hours", "features"}
        assert sorted(profile["features"]) == feature_keys
        coverage.update(key for key, value in profile["features"].items() if value is not None)
    assert {key: coverage[key] for key in feature_keys} == metadata["feature_nonmissing_counts"]
    return audit, audit_hash, payload


def verify_prior():
    equity_audit, equity_hash, feature_keys, _ = balanced.verify_prior()
    audit, audit_hash, payload = read_sealed(balanced.OUTPUT, balanced.PREFIX, equity_audit, feature_keys)
    assert audit["prior_equity_audit_sha256"] == equity_hash
    assert audit["prior_equity_files"] == equity_audit["files"]
    for key in CHAIN_KEYS[:5]:
        assert audit[key] == equity_audit[key]
    for key in CHAIN_KEYS[7:]:
        assert audit[key] is True
    assert audit["exact_tenth_reconstruction"] is True
    assert audit["tenth_profiles_reconstructed"] == equity_audit["complete"]
    assert audit["candidate_rank_start"] == balanced.CANDIDATE_OFFSET + 1
    assert audit["candidate_rank_end"] == CANDIDATE_OFFSET == 32500
    assert audit["candidate_count"] == balanced.CANDIDATE_COUNT
    assert audit["complete"] == 1328
    for key, value in equity_audit["selection_counts"].items():
        if key != "candidate_distinct_subjects":
            assert audit["selection_counts"][key] == value
    for path in los.PRIOR:
        prior = json.loads(path.read_bytes())
        assert all(not profile["profile_id"].startswith(PREFIX) for profile in prior["profiles"])
    for name in ("train_profiles", "dev_profiles", "sealed_test_profiles"):
        prior = json.loads((los.OUTPUT / f"{name}.json").read_bytes())
        assert all(not profile["profile_id"].startswith(PREFIX) for profile in prior["profiles"])
    assert all(not prefix.startswith(PREFIX) for prefix in (churn.PREFIX, equity.PREFIX, balanced.PREFIX))
    return audit, audit_hash, feature_keys, payload


def verify_sealed(output=OUTPUT):
    """Check the full prior hash chain and the newly sealed cohort without reporting clinical values."""
    prior, prior_hash, feature_keys, _ = verify_prior()
    audit, audit_hash, payload = read_sealed(output, PREFIX, prior, feature_keys)
    for key in CHAIN_KEYS:
        assert audit[key] == prior[key]
    assert audit["prior_balanced_audit_sha256"] == prior_hash
    assert audit["prior_balanced_files"] == prior["files"]
    assert audit["exact_tenth_reconstruction_verified_from_prior_audit"] is True
    assert audit["exact_eleventh_reconstruction"] is True
    assert audit["eleventh_profiles_reconstructed"] == prior["complete"] == 1328
    assert audit["candidate_rank_start"] == CANDIDATE_OFFSET + 1 == 32501
    assert audit["candidate_rank_end"] == CANDIDATE_OFFSET + CANDIDATE_COUNT == 35500
    assert audit["candidate_count"] == CANDIDATE_COUNT
    assert audit["selection_counts"]["candidate_distinct_subjects"] == audit["candidate_rank_end"]
    for key, value in prior["selection_counts"].items():
        if key != "candidate_distinct_subjects":
            assert audit["selection_counts"][key] == value
    return audit, audit_hash, payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=los.base.ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    prior_outputs = {los.OUTPUT.resolve(), churn.OUTPUT.resolve(), equity.OUTPUT.resolve(),
                     balanced.OUTPUT.resolve(), *(path.parent.resolve() for path in los.PRIOR)}
    assert args.output.resolve() not in prior_outputs, "All previous cohorts are immutable."
    profile_path = args.output / "sealed_test_profiles.json"
    audit_path = args.output / "cohort_audit.json"
    seal_path = args.output / "cohort_audit.sha256"
    assert not any(path.exists() for path in (profile_path, audit_path, seal_path)), "Output has already been prepared."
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
        assert len(stays) == CANDIDATE_OFFSET + CANDIDATE_COUNT == 35500
        assert all(stats[key] == value for key, value in audit["selection_counts"].items()
                   if key != "candidate_distinct_subjects")
        ordered = list(stays)
        assert ordered == sorted(ordered)
        previous_candidates = set(ordered[:CANDIDATE_OFFSET])
        eleventh = {subject: stays[subject] for subject in ordered[balanced.CANDIDATE_OFFSET:CANDIDATE_OFFSET]}
        twelfth = {subject: stays[subject] for subject in ordered[CANDIDATE_OFFSET:]}
        assert not set(twelfth) & (previous_candidates | excluded)
        assert len(eleventh) == balanced.CANDIDATE_COUNT and len(twelfth) == CANDIDATE_COUNT
        measured = {**eleventh, **twelfth}
        print("Verified prior checksums and candidate frame; extracting groups 11 and 12", flush=True)
        demo = los.read_demographics(archive, sources["patients"], sources["admissions"], measured)
        events, labs, lab_scan = los.scan_measurements(archive, sources["labevents"], measured)
        _, vitals, vital_scan = los.scan_measurements(archive, sources["chartevents"], measured, vital=True)

    reconstructed, eleventh_subjects, _, coverage11 = churn.reconstruct(
        eleventh, events, demo, labs, vitals, excluded, balanced.PREFIX, feature_keys)
    assert reconstructed == previous_test["profiles"], "Eleventh cohort failed exact reconstruction"
    assert coverage11 == previous_test["metadata"]["feature_nonmissing_counts"]
    print(f"Exact reconstruction of eleventh cohort ({len(reconstructed)} profiles) verified", flush=True)
    profiles, subjects, profile_stats, coverage = churn.reconstruct(
        twelfth, events, demo, labs, vitals, excluded, PREFIX, feature_keys)
    assert not subjects & (previous_candidates | excluded | eleventh_subjects)
    split_metadata = {"split": "sealed_test_profiles", "profiles": len(profiles),
                      "feature_nonmissing_counts": coverage, "feature_keys": feature_keys,
                      "clinical_hours": list(los.base.HOURS)}
    payload = {"metadata": split_metadata, "profiles": profiles}
    los.write_json(profile_path, payload)
    assert json.loads(profile_path.read_bytes()) == payload
    new_audit = {
        "schema_version": 1, "source_archive": args.archive.name,
        "source_members": source_metadata, "exclusions": exclusions,
        "source_verification": "ZIP directory CRC32 and sizes matched preceding extraction; large gzip streams read only through subject prefix boundary.",
        "selection": audit["selection"], "clinical_hours": audit["clinical_hours"],
        **{key: audit[key] for key in CHAIN_KEYS},
        "prior_balanced_audit_sha256": audit_hash, "prior_balanced_files": audit["files"],
        "exact_tenth_reconstruction_verified_from_prior_audit": True,
        "exact_eleventh_reconstruction": True, "eleventh_profiles_reconstructed": len(reconstructed),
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
        "files": {"sealed_test_profiles": {"sha256": churn.digest(profile_path.read_bytes()), "count": len(profiles)}},
        "elapsed_seconds": round(time.monotonic() - started, 2),
    }
    los.write_json(audit_path, new_audit)
    assert json.loads(audit_path.read_bytes()) == new_audit
    seal_path.write_text(f"{churn.digest(audit_path.read_bytes())}  {audit_path.name}\n", encoding="ascii")
    verify_sealed(args.output)
    print(f"Sealed twelfth cohort: {len(profiles)} complete, {CANDIDATE_COUNT - len(profiles)} incomplete; "
          f"113 features; elapsed {new_audit['elapsed_seconds']} s", flush=True)


if __name__ == "__main__":
    main()
