"""Extract the next fixed 3,000 eligible ICU subjects for pressure confirmation.

Reconstruct the previous cohort from the same MIMIC-IV members to establish
disjointness at the source subject level. Export only relative profiles.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

import prepare_stability_cohort as base


OUTPUT = base.ROOT / "output/icu_pressure_confirmation/clinical_cohort.json"
CANDIDATE_OFFSET = 2500
CANDIDATE_COUNT = 3000


def verify_h24(stays, events, profiles):
    """Check every exported initial score against its actual available lab rows."""
    complete_subjects = set()
    profile_iterator = iter(profiles)
    for subject, stay in stays.items():
        end = stay.intime + timedelta(hours=24)
        available = {
            component: [event.value for event in events[subject]
                        if event.component == component and stay.intime < event.chart <= event.store <= end]
            for component in base.COMPONENTS
        }
        if not all(available.values()):
            continue
        profile = next(profile_iterator)
        worst = {
            "platelet": min(available["platelet"]),
            "bilirubin": max(available["bilirubin"]),
            "creatinine": max(available["creatinine"]),
        }
        assert profile["scores"][0] == sum(base.score_components(worst))
        assert profile["zone"] == stay.zone
        assert profile["residual_hours"] == (stay.outtime - end).total_seconds() / 3600 > 0
        complete_subjects.add(subject)
    assert next(profile_iterator, None) is None
    assert len(complete_subjects) == len(profiles)
    return complete_subjects


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=base.ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()

    previous_bytes = base.OUTPUT.read_bytes()
    previous = json.loads(previous_bytes)
    previous_metadata = previous["metadata"]
    assert previous_metadata["candidate_subject_limit"] == CANDIDATE_OFFSET
    assert previous_metadata["counts"]["candidate_distinct_subjects"] == CANDIDATE_OFFSET
    assert previous_metadata["clinical_hours"] == list(base.HOURS)
    assert previous_metadata["lab_items"] == {
        item: {"component": component, "unit": unit} for item, (component, unit) in base.ITEMS.items()
    }
    excluded, exclusion_metadata = base.excluded_subjects()
    assert exclusion_metadata == previous_metadata["exclusions"]
    selection_stats = Counter()
    scan_stats = Counter()
    prior_stats = Counter()
    confirmation_stats = Counter()

    with zipfile.ZipFile(args.archive) as archive:
        icu = base.member(archive, "/icu/icustays.csv.gz")
        labs = base.member(archive, "/hosp/labevents.csv.gz")
        source_members = {"icustays": base.source_metadata(icu), "labevents": base.source_metadata(labs)}
        assert args.archive.name == previous_metadata["source_archive"]
        assert source_members == previous_metadata["source_members"]
        all_stays = base.choose_stays(archive, icu, excluded, CANDIDATE_OFFSET + CANDIDATE_COUNT,
                                      selection_stats)
        ordered_subjects = list(all_stays)
        assert ordered_subjects == sorted(ordered_subjects)
        assert len(ordered_subjects) == CANDIDATE_OFFSET + CANDIDATE_COUNT
        assert selection_stats["eligible_distinct_subjects_all_icu_stays"] == (
            previous_metadata["counts"]["eligible_distinct_subjects_all_icu_stays"]
        )
        previous_stays = {subject: all_stays[subject] for subject in ordered_subjects[:CANDIDATE_OFFSET]}
        confirmation_stays = {subject: all_stays[subject] for subject in ordered_subjects[CANDIDATE_OFFSET:]}
        previous_candidates = set(previous_stays)
        confirmation_candidates = set(confirmation_stays)
        assert not previous_candidates & confirmation_candidates
        assert not (previous_candidates | confirmation_candidates) & excluded
        print(f"Reconstructing {len(previous_stays):,} earlier candidates and extracting "
              f"{len(confirmation_stays):,} fresh candidates", flush=True)
        # A single ordered lab scan supports exact reconstruction of both cohorts.
        events = base.scan_labs(archive, labs, all_stays, scan_stats)
        prior_profiles = base.build_profiles(previous_stays, events, excluded, prior_stats)
        assert prior_profiles == previous["profiles"], "Previous cohort did not reconstruct exactly"
        assert prior_stats["candidate_missing_h24_complete_score"] == (
            previous_metadata["counts"]["candidate_missing_h24_complete_score"]
        )
        prior_complete = verify_h24(previous_stays, events, prior_profiles)
        profiles = base.build_profiles(confirmation_stays, events, excluded | previous_candidates,
                                       confirmation_stats)
        confirmation_complete = verify_h24(confirmation_stays, events, profiles)
        assert not confirmation_complete & (prior_complete | previous_candidates | excluded)
        assert len(profiles) + confirmation_stats["candidate_missing_h24_complete_score"] == CANDIDATE_COUNT
        for index, profile in enumerate(profiles, 1):
            profile["profile_id"] = f"PC{index:04d}"
        assert len(set(p["profile_id"] for p in profiles)) == len(profiles)
        assert not set(p["profile_id"] for p in profiles) & set(p["profile_id"] for p in prior_profiles)
        assert profiles

    confirmation_stats["candidate_distinct_subjects"] = CANDIDATE_COUNT
    metadata = {
        "schema_version": 1,
        "source_archive": args.archive.name,
        "source_members": source_members,
        "exclusions": exclusion_metadata,
        "candidate_selection": (
            "First eligible mapped ICU stay (earliest intime, then stay_id) per subject after exclusion, "
            "with outtime strictly after h24; candidates ranked by ascending subject_id. "
            "Skip the first 2500 candidates and select the next 3000 before evaluating clinical completeness."
        ),
        "candidate_subject_offset": CANDIDATE_OFFSET,
        "candidate_subject_limit": CANDIDATE_COUNT,
        "candidate_rank_start_one_based": CANDIDATE_OFFSET + 1,
        "candidate_rank_end_one_based": CANDIDATE_OFFSET + CANDIDATE_COUNT,
        "prior_cohort": {
            "path": str(base.OUTPUT.relative_to(base.ROOT)).replace("\\", "/"),
            "sha256": hashlib.sha256(previous_bytes).hexdigest(),
            "previous_candidate_distinct_subjects": len(previous_candidates),
            "previous_complete_unique_subjects": len(prior_complete),
            "previous_incomplete_candidate_subjects": len(previous_candidates - prior_complete),
            "previous_profiles_reconstructed_exactly": True,
            "candidate_subject_overlap_count": len(previous_candidates & confirmation_candidates),
            "complete_subject_overlap_count": len(prior_complete & confirmation_complete),
            "confirmation_complete_overlap_with_previous_candidates": len(confirmation_complete & previous_candidates),
            "confirmation_candidate_overlap_with_original_exclusions": len(confirmation_candidates & excluded),
        },
        "clinical_hours": list(base.HOURS),
        "lab_items": previous_metadata["lab_items"],
        "score_definition": previous_metadata["score_definition"],
        "residual_hours_definition": previous_metadata["residual_hours_definition"],
        "limitations": previous_metadata["limitations"],
        "counts": dict(confirmation_stats),
        "selection_counts_for_combined_candidate_prefix": dict(selection_stats),
        "lab_scan_counts_for_combined_candidate_prefix": dict(scan_stats),
        "zone_counts": dict(Counter(profile["zone"] for profile in profiles)),
        "h24_score_counts": dict(sorted(Counter(profile["scores"][0] for profile in profiles).items())),
        "validation": {
            "source_members_and_original_exclusions_match_previous": True,
            "previous_cohort_profiles_reconstructed_exactly": True,
            "labevents_prefix_sorted_by_subject": True,
            "all_profiles_exactly_one_nonoverlapping_subject": True,
            "no_overlap_with_previous_incomplete_or_complete_candidates": True,
            "all_profiles_have_complete_h24_and_positive_residual": True,
            "all_initial_scores_rechecked_against_labs": True,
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
