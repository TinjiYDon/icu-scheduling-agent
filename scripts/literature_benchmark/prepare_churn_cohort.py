"""Extract the independent ninth h24 cohort for the churn refinement study."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import time
import zipfile

import prepare_los_cohorts as los


OUTPUT = los.base.ROOT / "output/icu_churn_refinement"
CANDIDATE_OFFSET = los.BOUNDARIES[-1]
CANDIDATE_COUNT = 3000
PREFIX = "CH"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def verify_prior():
    audit_bytes = (los.OUTPUT / "cohort_audit.json").read_bytes()
    audit = json.loads(audit_bytes)
    assert audit["schema_version"] == 1
    assert len(audit["groups"]) == len(los.BOUNDARIES) - 1 == 8
    assert [g["candidate_rank_end"] for g in audit["groups"]] == list(los.BOUNDARIES[1:])
    assert [g["candidate_rank_start"] for g in audit["groups"]] == [n + 1 for n in los.BOUNDARIES[:-1]]
    hashes = []
    for index, path in enumerate(los.PRIOR):
        raw = path.read_bytes()
        sha256 = digest(raw)
        group = audit["groups"][index]
        assert group["exact_previous_reconstruction"] is True
        assert group["previous_sha256"] == sha256
        cohort = json.loads(raw)
        meta = cohort["metadata"]
        assert meta.get("candidate_subject_offset", 0) == los.BOUNDARIES[index]
        assert meta["candidate_subject_limit"] == los.BOUNDARIES[index + 1] - los.BOUNDARIES[index]
        assert meta["source_archive"] == audit["source_archive"]
        assert meta["source_members"] == {name: audit["source_members"][name] for name in ("icustays", "labevents")}
        assert meta["exclusions"] == audit["exclusions"]
        assert meta["clinical_hours"] == audit["clinical_hours"]
        assert len(cohort["profiles"]) == group["complete"] == meta["counts"]["complete_unique_subjects"]
        assert all(meta["validation"].values())
        if index == 1:
            assert meta["prior_cohort"]["sha256"] == hashes[0]
        elif index >= 2:
            assert [row["sha256"] for row in meta["prior_cohorts"]] == hashes
        hashes.append(sha256)

    previous_ids = set()
    feature_keys = None
    previous_test = None
    for name, groups in (("train_profiles", audit["groups"][:6]),
                         ("dev_profiles", audit["groups"][6:7]),
                         ("sealed_test_profiles", audit["groups"][7:])):
        raw = (los.OUTPUT / f"{name}.json").read_bytes()
        assert digest(raw) == audit["files"][name]["sha256"]
        payload = json.loads(raw)
        meta, profiles = payload["metadata"], payload["profiles"]
        assert len(profiles) == meta["profiles"] == sum(g["complete"] for g in groups) == audit["files"][name]["count"]
        assert meta["clinical_hours"] == audit["clinical_hours"]
        assert meta["split"] == name
        if feature_keys is None:
            feature_keys = meta["feature_keys"]
        assert meta["feature_keys"] == feature_keys
        assert len(feature_keys) == 113
        coverage = Counter()
        for profile in profiles:
            assert profile["profile_id"] not in previous_ids
            previous_ids.add(profile["profile_id"])
            assert sorted(profile["features"]) == feature_keys
            coverage.update(key for key, value in profile["features"].items() if value is not None)
        assert {key: coverage[key] for key in feature_keys} == meta["feature_nonmissing_counts"]
        if name == "sealed_test_profiles":
            previous_test = payload
    assert previous_test is not None and len(previous_ids) == sum(g["complete"] for g in audit["groups"])
    assert all(not profile_id.startswith(PREFIX) for profile_id in previous_ids)
    return audit, digest(audit_bytes), feature_keys, previous_test


def reconstruct(stays, events, demo, labs, vitals, excluded, prefix, feature_keys):
    stats = Counter()
    records = los.base.build_profiles(stays, events, excluded, stats)
    subjects, reasons = los.tie.verify_all_snapshots(stays, events, records)
    assert len(records) + stats["candidate_missing_h24_complete_score"] == len(stays)
    assert all(stats[key] == count for key, count in reasons.items())
    assert not subjects & excluded
    coverage = Counter()
    for number, (subject, record) in enumerate(zip((s for s in stays if s in subjects), records), 1):
        record["profile_id"] = f"{prefix}{number:04d}"
        features = los.flatten_features(demo[subject], labs.get(subject, {}), vitals.get(subject, {}), True)
        assert sorted(features) == feature_keys
        assert all(value is None or isinstance(value, str) or math.isfinite(value) for value in features.values())
        record["features"] = features
        assert set(record) == {"profile_id", "zone", "scores", "residual_hours", "features"}
        coverage.update(key for key, value in features.items() if value is not None)
    for feature in ("lab_platelet_min", "lab_bilirubin_max", "lab_creatinine_max"):
        assert coverage[feature] == len(records)
    return records, subjects, dict(stats), {key: coverage[key] for key in feature_keys}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=los.base.ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    assert args.output.resolve() != los.OUTPUT.resolve(), "The previous LOS cohorts are immutable."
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
        ninth = {subject: stays[subject] for subject in ordered[CANDIDATE_OFFSET:]}
        eighth = {subject: stays[subject] for subject in ordered[los.BOUNDARIES[-2]:CANDIDATE_OFFSET]}
        assert not set(ninth) & (previous_candidates | excluded)
        assert len(ninth) == len(eighth) == CANDIDATE_COUNT
        measured = {**eighth, **ninth}
        print("Verified prior checksums and candidate frame; extracting groups 8 and 9", flush=True)
        demo = los.read_demographics(archive, sources["patients"], sources["admissions"], measured)
        events, labs, lab_scan = los.scan_measurements(archive, sources["labevents"], measured)
        _, vitals, vital_scan = los.scan_measurements(archive, sources["chartevents"], measured, vital=True)

    reconstructed, eighth_subjects, _, coverage8 = reconstruct(
        eighth, events, demo, labs, vitals, excluded, los.PREFIXES[-1], feature_keys)
    assert reconstructed == previous_test["profiles"], "Eighth cohort failed exact reconstruction"
    assert coverage8 == previous_test["metadata"]["feature_nonmissing_counts"]
    print(f"Exact reconstruction of eighth cohort ({len(reconstructed)} profiles) verified", flush=True)
    profiles, subjects, profile_stats, coverage = reconstruct(
        ninth, events, demo, labs, vitals, excluded, PREFIX, feature_keys)
    assert not subjects & (previous_candidates | excluded | eighth_subjects)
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
        "prior_los_audit_sha256": audit_hash,
        "prior_los_files": audit["files"], "prior_groups": audit["groups"],
        "prior_first_seven_cohort_hash_chain_verified": True,
        "exact_eighth_reconstruction": True,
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
        "files": {"sealed_test_profiles": {"sha256": digest(path.read_bytes()), "count": len(profiles)}},
        "elapsed_seconds": round(time.monotonic() - started, 2),
    }
    los.write_json(args.output / "cohort_audit.json", new_audit)
    print(f"Sealed ninth cohort: {len(profiles)} complete, {CANDIDATE_COUNT - len(profiles)} incomplete; "
          f"113 features; elapsed {new_audit['elapsed_seconds']} s", flush=True)


if __name__ == "__main__":
    main()
