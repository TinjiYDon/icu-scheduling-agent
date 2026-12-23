"""Extract and seal the independent fifteenth h24 cohort for joint window evaluation."""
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
import prepare_placement_cohort as placement
import prepare_transfer_risk_cohort as transfer
import prepare_joint_cohort as previous


OUTPUT = los.base.ROOT / "output/icu_ward_competition/independent"
CANDIDATE_OFFSET = previous.CANDIDATE_OFFSET + previous.CANDIDATE_COUNT
CANDIDATE_COUNT = 3000
PREFIX = "WCR"

CHAIN_KEYS = previous.CHAIN_KEYS + (
    "prior_transfer_risk_audit_sha256", "prior_transfer_risk_files",
    "exact_twelfth_reconstruction_verified_from_prior_audit",
)


def verify_prior():
    audit, audit_hash, payload = previous.verify_sealed()
    feature_keys = payload["metadata"]["feature_keys"]
    assert audit["candidate_rank_start"] == 38501
    assert audit["candidate_rank_end"] == CANDIDATE_OFFSET == 41500
    assert audit["complete"] == 1294
    for path in los.PRIOR:
        prior = json.loads(path.read_bytes())
        assert all(not profile["profile_id"].startswith(PREFIX) for profile in prior["profiles"])
    for name in ("train_profiles", "dev_profiles", "sealed_test_profiles"):
        prior = json.loads((los.OUTPUT / f"{name}.json").read_bytes())
        assert all(not profile["profile_id"].startswith(PREFIX) for profile in prior["profiles"])
    assert all(not prefix.startswith(PREFIX) for prefix in
               (churn.PREFIX, equity.PREFIX, balanced.PREFIX, placement.PREFIX, transfer.PREFIX, previous.PREFIX))
    return audit, audit_hash, feature_keys, payload


def verify_sealed(output=OUTPUT):
    """Verify the prior hash chain, the current seal and the inherited feature schema."""
    prior, prior_hash, feature_keys, _ = verify_prior()
    audit, audit_hash, payload = placement.read_sealed(output, PREFIX, prior, feature_keys)
    for key in CHAIN_KEYS:
        assert audit[key] == prior[key]
    assert audit["prior_joint_audit_sha256"] == prior_hash
    assert audit["prior_joint_files"] == prior["files"]
    assert audit["exact_thirteenth_reconstruction_verified_from_prior_audit"] is True
    assert audit["exact_fourteenth_reconstruction"] is True
    assert audit["fourteenth_profiles_reconstructed"] == prior["complete"] == 1294
    assert audit["candidate_rank_start"] == CANDIDATE_OFFSET + 1 == 41501
    assert audit["candidate_rank_end"] == CANDIDATE_OFFSET + CANDIDATE_COUNT == 44500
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
                     balanced.OUTPUT.resolve(), placement.OUTPUT.resolve(), transfer.OUTPUT.resolve(), previous.OUTPUT.resolve(), *(path.parent.resolve() for path in los.PRIOR)}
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
        assert len(stays) == CANDIDATE_OFFSET + CANDIDATE_COUNT == 44500
        assert all(stats[key] == value for key, value in audit["selection_counts"].items()
                   if key != "candidate_distinct_subjects")
        ordered = list(stays)
        assert ordered == sorted(ordered)
        previous_candidates = set(ordered[:CANDIDATE_OFFSET])
        fourteenth = {subject: stays[subject] for subject in ordered[previous.CANDIDATE_OFFSET:CANDIDATE_OFFSET]}
        fifteenth = {subject: stays[subject] for subject in ordered[CANDIDATE_OFFSET:]}
        assert not set(fifteenth) & (previous_candidates | excluded)
        assert len(fourteenth) == previous.CANDIDATE_COUNT and len(fifteenth) == CANDIDATE_COUNT
        measured = {**fourteenth, **fifteenth}
        print("Verified prior checksums and candidate frame; extracting groups 14 and 15", flush=True)
        demo = los.read_demographics(archive, sources["patients"], sources["admissions"], measured)
        events, labs, lab_scan = los.scan_measurements(archive, sources["labevents"], measured)
        _, vitals, vital_scan = los.scan_measurements(archive, sources["chartevents"], measured, vital=True)

    reconstructed, fourteenth_subjects, _, coverage14 = churn.reconstruct(
        fourteenth, events, demo, labs, vitals, excluded, previous.PREFIX, feature_keys)
    assert reconstructed == previous_test["profiles"], "Fourteenth cohort failed exact reconstruction"
    assert coverage14 == previous_test["metadata"]["feature_nonmissing_counts"]
    print(f"Exact reconstruction of fourteenth cohort ({len(reconstructed)} profiles) verified", flush=True)
    profiles, subjects, profile_stats, coverage = churn.reconstruct(
        fifteenth, events, demo, labs, vitals, excluded, PREFIX, feature_keys)
    assert not subjects & (previous_candidates | excluded | fourteenth_subjects)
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
        "prior_joint_audit_sha256": audit_hash, "prior_joint_files": audit["files"],
        "exact_thirteenth_reconstruction_verified_from_prior_audit": True,
        "exact_fourteenth_reconstruction": True, "fourteenth_profiles_reconstructed": len(reconstructed),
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
    print(f"Sealed fifteenth cohort: {len(profiles)} complete, {CANDIDATE_COUNT - len(profiles)} incomplete; "
          f"113 features; elapsed {new_audit['elapsed_seconds']} s", flush=True)


if __name__ == "__main__":
    main()





