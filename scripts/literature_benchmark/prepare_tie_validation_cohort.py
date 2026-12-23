"""Extract a disjoint clinical cohort for equal-objective tie validation.

The candidate order is fixed before checking clinical completeness. Both earlier
cohorts are reconstructed from MIMIC-IV and all their candidates are excluded.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

import prepare_pressure_confirmation_cohort as pressure
import prepare_stability_cohort as base


OUTPUT = base.ROOT / "output/icu_tie_optimization/clinical_cohort.json"
CANDIDATE_OFFSET = pressure.CANDIDATE_OFFSET + pressure.CANDIDATE_COUNT
CANDIDATE_COUNT = 3000


def verify_all_snapshots(stays, events, profiles):
    """Recheck initial completeness, actual lab values and carry-forward by hour."""
    subjects = pressure.verify_h24(stays, events, profiles)
    profile_iterator = iter(profiles)
    reasons = Counter()
    for subject, stay in stays.items():
        if subject not in subjects:
            continue
        profile = next(profile_iterator)
        expected = []
        for hour in base.HOURS:
            end = stay.intime + timedelta(hours=hour)
            start = end - timedelta(hours=24)
            available = {component: [] for component in base.COMPONENTS}
            if end < stay.outtime:
                for event in events[subject]:
                    if start < event.chart <= event.store <= end:
                        assert stay.intime < event.chart <= event.store < stay.outtime
                        available[event.component].append(event.value)
            if all(available.values()):
                score = sum(base.score_components({
                    "platelet": min(available["platelet"]),
                    "bilirubin": max(available["bilirubin"]),
                    "creatinine": max(available["creatinine"]),
                }))
                reasons["snapshot_observed"] += 1
            else:
                assert expected, "Missing initial score in a complete profile"
                score = expected[-1]
                reason = "snapshot_after_discharge" if end >= stay.outtime else "snapshot_missing_component"
                reasons[reason] += 1
            assert type(score) is int and 0 <= score <= 12
            expected.append(score)
        assert profile["scores"] == expected
    assert next(profile_iterator, None) is None
    assert sum(reasons.values()) == len(profiles) * len(base.HOURS)
    return subjects, reasons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=base.ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()

    previous_paths = (base.OUTPUT, pressure.OUTPUT)
    previous_bytes = [path.read_bytes() for path in previous_paths]
    previous = [json.loads(raw) for raw in previous_bytes]
    prior_hashes = [hashlib.sha256(raw).hexdigest() for raw in previous_bytes]
    previous_metadata = [cohort["metadata"] for cohort in previous]
    assert previous_metadata[1]["prior_cohort"]["sha256"] == prior_hashes[0]
    assert previous_metadata[0]["candidate_subject_limit"] == pressure.CANDIDATE_OFFSET
    assert previous_metadata[1]["candidate_subject_offset"] == pressure.CANDIDATE_OFFSET
    assert previous_metadata[1]["candidate_subject_limit"] == pressure.CANDIDATE_COUNT
    excluded, exclusion_metadata = base.excluded_subjects()
    selection_stats = Counter()
    scan_stats = Counter()
    fresh_stats = Counter()

    with zipfile.ZipFile(args.archive) as archive:
        icu = base.member(archive, "/icu/icustays.csv.gz")
        labs = base.member(archive, "/hosp/labevents.csv.gz")
        source_members = {"icustays": base.source_metadata(icu), "labevents": base.source_metadata(labs)}
        for metadata in previous_metadata:
            assert metadata["source_archive"] == args.archive.name
            assert metadata["source_members"] == source_members
            assert metadata["exclusions"] == exclusion_metadata
            assert metadata["clinical_hours"] == list(base.HOURS)
            assert metadata["lab_items"] == {
                item: {"component": component, "unit": unit} for item, (component, unit) in base.ITEMS.items()
            }
            assert all(metadata["validation"].values())
        assert previous_metadata[0]["score_definition"] == previous_metadata[1]["score_definition"]
        assert previous_metadata[0]["residual_hours_definition"] == previous_metadata[1]["residual_hours_definition"]

        all_stays = base.choose_stays(archive, icu, excluded, CANDIDATE_OFFSET + CANDIDATE_COUNT,
                                      selection_stats)
        ordered_subjects = list(all_stays)
        assert ordered_subjects == sorted(ordered_subjects)
        assert len(ordered_subjects) == CANDIDATE_OFFSET + CANDIDATE_COUNT
        assert selection_stats["eligible_distinct_subjects_all_icu_stays"] == (
            previous_metadata[0]["counts"]["eligible_distinct_subjects_all_icu_stays"]
        )
        boundaries = (0, pressure.CANDIDATE_OFFSET, CANDIDATE_OFFSET, CANDIDATE_OFFSET + CANDIDATE_COUNT)
        candidate_groups = [
            {subject: all_stays[subject] for subject in ordered_subjects[start:end]}
            for start, end in zip(boundaries, boundaries[1:])
        ]
        prior_candidates = set(candidate_groups[0]) | set(candidate_groups[1])
        fresh_candidates = set(candidate_groups[2])
        assert len(prior_candidates) == CANDIDATE_OFFSET
        assert len(fresh_candidates) == CANDIDATE_COUNT
        assert not prior_candidates & fresh_candidates
        assert not (prior_candidates | fresh_candidates) & excluded
        print(f"Reconstructing {len(prior_candidates):,} earlier candidates and extracting "
              f"{len(fresh_candidates):,} fresh candidates", flush=True)
        events = base.scan_labs(archive, labs, all_stays, scan_stats)

        prior_complete = set()
        prior_records = []
        for index, (stays, cohort, metadata, prefix, path, digest) in enumerate(zip(
                candidate_groups[:2], previous, previous_metadata, ("C", "PC"), previous_paths, prior_hashes)):
            stats = Counter()
            profiles = base.build_profiles(stays, events, excluded, stats)
            for number, profile in enumerate(profiles, 1):
                profile["profile_id"] = f"{prefix}{number:04d}"
            assert profiles == cohort["profiles"], f"Earlier cohort {index + 1} failed exact reconstruction"
            subjects, reasons = verify_all_snapshots(stays, events, profiles)
            assert all(stats[key] == count == metadata["counts"][key] for key, count in reasons.items())
            assert not subjects & prior_complete
            prior_complete.update(subjects)
            assert len(stays) == metadata["counts"]["candidate_distinct_subjects"]
            assert len(stays) - len(subjects) == stats["candidate_missing_h24_complete_score"] == (
                metadata["counts"]["candidate_missing_h24_complete_score"]
            )
            prior_records.append({
                "path": path.relative_to(base.ROOT).as_posix(),
                "sha256": digest,
                "candidate_rank_start_one_based": boundaries[index] + 1,
                "candidate_rank_end_one_based": boundaries[index + 1],
                "candidate_distinct_subjects": len(stays),
                "complete_unique_subjects": len(subjects),
                "incomplete_candidate_subjects": len(stays) - len(subjects),
                "profiles_reconstructed_exactly": True,
                "fresh_candidate_subject_overlap_count": len(set(stays) & fresh_candidates),
            })

        fresh_stays = candidate_groups[2]
        profiles = base.build_profiles(fresh_stays, events, excluded | prior_candidates, fresh_stats)
        fresh_complete, reasons = verify_all_snapshots(fresh_stays, events, profiles)
        assert all(fresh_stats[key] == count for key, count in reasons.items())
        assert not fresh_complete & (prior_candidates | prior_complete | excluded)
        assert len(profiles) + fresh_stats["candidate_missing_h24_complete_score"] == CANDIDATE_COUNT
        for number, profile in enumerate(profiles, 1):
            profile["profile_id"] = f"TV{number:04d}"
        assert profiles and len({p["profile_id"] for p in profiles}) == len(profiles)
        previous_ids = {p["profile_id"] for cohort in previous for p in cohort["profiles"]}
        assert not previous_ids & {p["profile_id"] for p in profiles}
        assert all(set(profile) == {"profile_id", "zone", "scores", "residual_hours"} for profile in profiles)

    fresh_stats["candidate_distinct_subjects"] = CANDIDATE_COUNT
    metadata = {
        "schema_version": 1,
        "source_archive": args.archive.name,
        "source_members": source_members,
        "exclusions": exclusion_metadata,
        "candidate_selection": (
            "First eligible mapped ICU stay (earliest intime, then stay_id) per subject after exclusion, "
            "with outtime strictly after h24; candidates ranked by ascending subject_id. "
            "Skip the first 5500 candidates and select the next 3000 before evaluating clinical completeness."
        ),
        "candidate_subject_offset": CANDIDATE_OFFSET,
        "candidate_subject_limit": CANDIDATE_COUNT,
        "candidate_rank_start_one_based": CANDIDATE_OFFSET + 1,
        "candidate_rank_end_one_based": CANDIDATE_OFFSET + CANDIDATE_COUNT,
        "prior_cohorts": prior_records,
        "prior_candidate_distinct_subjects": len(prior_candidates),
        "prior_complete_unique_subjects": len(prior_complete),
        "prior_incomplete_candidate_subjects": len(prior_candidates - prior_complete),
        "fresh_candidate_overlap_with_prior_candidates": len(fresh_candidates & prior_candidates),
        "fresh_complete_overlap_with_prior_candidates": len(fresh_complete & prior_candidates),
        "fresh_complete_overlap_with_prior_complete": len(fresh_complete & prior_complete),
        "fresh_candidate_overlap_with_original_exclusions": len(fresh_candidates & excluded),
        "clinical_hours": list(base.HOURS),
        "lab_items": previous_metadata[0]["lab_items"],
        "score_definition": previous_metadata[0]["score_definition"],
        "residual_hours_definition": previous_metadata[0]["residual_hours_definition"],
        "limitations": previous_metadata[0]["limitations"],
        "counts": dict(fresh_stats),
        "selection_counts_for_combined_candidate_prefix": dict(selection_stats),
        "lab_scan_counts_for_combined_candidate_prefix": dict(scan_stats),
        "zone_counts": dict(Counter(profile["zone"] for profile in profiles)),
        "h24_score_counts": dict(sorted(Counter(profile["scores"][0] for profile in profiles).items())),
        "validation": {
            "source_members_and_original_exclusions_match_both_previous": True,
            "both_previous_cohorts_profiles_reconstructed_exactly": True,
            "labevents_prefix_sorted_by_subject": True,
            "all_profiles_exactly_one_nonoverlapping_subject": True,
            "no_overlap_with_previous_incomplete_or_complete_candidates": True,
            "all_profiles_have_complete_h24_and_positive_residual": True,
            "all_initial_scores_rechecked_against_labs": True,
            "all_snapshots_and_carry_forward_rechecked_against_labs": True,
            "all_used_events_within_chart_store_and_stay_limits": True,
            "all_scores_integer_in_0_to_12": True,
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"metadata": metadata, "profiles": profiles}, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(json.dumps(metadata["counts"], ensure_ascii=False), flush=True)
    print(f"Wrote {len(profiles):,} fresh profiles to {args.output}", flush=True)


if __name__ == "__main__":
    main()
