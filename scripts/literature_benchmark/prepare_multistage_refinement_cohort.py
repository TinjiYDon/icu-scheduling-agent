"""Extract the fixed next 3000 candidates for multi-stage refinement validation."""
from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from collections import Counter
from pathlib import Path

import prepare_pressure_confirmation_cohort as pressure
import prepare_stability_cohort as base
import prepare_tie_validation_cohort as tie
import prepare_tie_refinement_cohort as refinement
import prepare_waiting_cohort as waiting
import prepare_multistage_cohort as multistage


OUTPUT = base.ROOT / "output/icu_multistage_refinement/clinical_cohort.json"
CANDIDATE_OFFSET = multistage.CANDIDATE_OFFSET + multistage.CANDIDATE_COUNT
CANDIDATE_COUNT = 3000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=base.ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()

    assert CANDIDATE_OFFSET == 17500 and CANDIDATE_COUNT == 3000
    paths = (base.OUTPUT, pressure.OUTPUT, tie.OUTPUT, refinement.OUTPUT, waiting.OUTPUT, multistage.OUTPUT)
    raw = [path.read_bytes() for path in paths]
    previous = [json.loads(data) for data in raw]
    hashes = [hashlib.sha256(data).hexdigest() for data in raw]
    previous_metadata = [cohort["metadata"] for cohort in previous]
    assert previous_metadata[1]["prior_cohort"]["sha256"] == hashes[0]
    assert previous_metadata[1]["prior_cohort"]["path"] == paths[0].relative_to(base.ROOT).as_posix()
    for index in range(2, len(previous_metadata)):
        assert [row["sha256"] for row in previous_metadata[index]["prior_cohorts"]] == hashes[:index]
        assert [row["path"] for row in previous_metadata[index]["prior_cohorts"]] == [
            path.relative_to(base.ROOT).as_posix() for path in paths[:index]
        ]
    boundaries = (0, pressure.CANDIDATE_OFFSET, tie.CANDIDATE_OFFSET, refinement.CANDIDATE_OFFSET,
                  waiting.CANDIDATE_OFFSET, multistage.CANDIDATE_OFFSET, CANDIDATE_OFFSET,
                  CANDIDATE_OFFSET + CANDIDATE_COUNT)
    excluded, exclusions = base.excluded_subjects()
    selection_stats = Counter()
    scan_stats = Counter()
    fresh_stats = Counter()

    with zipfile.ZipFile(args.archive) as archive:
        icu = base.member(archive, "/icu/icustays.csv.gz")
        labs = base.member(archive, "/hosp/labevents.csv.gz")
        source_members = {"icustays": base.source_metadata(icu), "labevents": base.source_metadata(labs)}
        for index, metadata in enumerate(previous_metadata):
            assert metadata["source_archive"] == args.archive.name
            assert metadata["source_members"] == source_members
            assert metadata["exclusions"] == exclusions
            assert metadata["clinical_hours"] == list(base.HOURS)
            assert metadata["lab_items"] == {
                item: {"component": component, "unit": unit} for item, (component, unit) in base.ITEMS.items()
            }
            assert metadata["score_definition"] == previous_metadata[0]["score_definition"]
            assert metadata["residual_hours_definition"] == previous_metadata[0]["residual_hours_definition"]
            assert metadata.get("candidate_subject_offset", 0) == boundaries[index]
            assert metadata["candidate_subject_limit"] == boundaries[index + 1] - boundaries[index]
            assert all(metadata["validation"].values())
        all_stays = base.choose_stays(archive, icu, excluded, boundaries[-1], selection_stats)
        ordered = list(all_stays)
        assert ordered == sorted(ordered) and len(ordered) == boundaries[-1]
        assert selection_stats["eligible_distinct_subjects_all_icu_stays"] == (
            previous_metadata[0]["counts"]["eligible_distinct_subjects_all_icu_stays"]
        )
        groups = [
            {subject: all_stays[subject] for subject in ordered[start:end]}
            for start, end in zip(boundaries, boundaries[1:])
        ]
        prior_candidates = set().union(*(set(group) for group in groups[:-1]))
        fresh_candidates = set(groups[-1])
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
                groups[:-1], previous, previous_metadata, ("C", "PC", "TV", "TR", "WO", "MS"), paths, hashes)):
            stats = Counter()
            profiles = base.build_profiles(stays, events, excluded, stats)
            for number, profile in enumerate(profiles, 1):
                profile["profile_id"] = f"{prefix}{number:04d}"
            assert profiles == cohort["profiles"], f"Earlier cohort {index + 1} failed exact reconstruction"
            subjects, reasons = tie.verify_all_snapshots(stays, events, profiles)
            assert all(stats[key] == count == metadata["counts"][key] for key, count in reasons.items())
            assert len(subjects) == metadata["counts"]["complete_unique_subjects"]
            assert subjects <= set(stays)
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

        assert len(prior_records) == 6 and len(prior_complete) == 7456
        assert prior_complete <= prior_candidates
        assert len(prior_candidates - prior_complete) == 10044
        assert prior_records[-1]["complete_unique_subjects"] == 1306

        fresh_stays = groups[-1]
        profiles = base.build_profiles(fresh_stays, events, excluded | prior_candidates, fresh_stats)
        fresh_complete, reasons = tie.verify_all_snapshots(fresh_stays, events, profiles)
        assert all(fresh_stats[key] == count for key, count in reasons.items())
        assert fresh_complete <= fresh_candidates
        assert not fresh_complete & (prior_candidates | prior_complete | excluded)
        assert len(profiles) + fresh_stats["candidate_missing_h24_complete_score"] == CANDIDATE_COUNT
        for number, profile in enumerate(profiles, 1):
            profile["profile_id"] = f"MR{number:04d}"
        assert profiles and len({p["profile_id"] for p in profiles}) == len(profiles)
        previous_ids = {p["profile_id"] for cohort in previous for p in cohort["profiles"]}
        assert not previous_ids & {p["profile_id"] for p in profiles}
        assert all(set(profile) == {"profile_id", "zone", "scores", "residual_hours"} for profile in profiles)

    fresh_stats["candidate_distinct_subjects"] = CANDIDATE_COUNT
    metadata = {
        "schema_version": 1,
        "source_archive": args.archive.name,
        "source_members": source_members,
        "exclusions": exclusions,
        "candidate_selection": (
            "First eligible mapped ICU stay (earliest intime, then stay_id) per subject after exclusion, "
            "with outtime strictly after h24; candidates ranked by ascending subject_id. "
            "Skip the first 17500 candidates and select the next 3000 before evaluating clinical completeness."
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
        "fresh_complete_overlap_with_prior_incomplete": len(fresh_complete & (prior_candidates - prior_complete)),
        "fresh_candidate_overlap_with_prior_incomplete": len(fresh_candidates & (prior_candidates - prior_complete)),
        "fresh_complete_overlap_with_original_exclusions": len(fresh_complete & excluded),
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
            "source_members_and_original_exclusions_match_all_previous": True,
            "all_six_previous_cohorts_profiles_reconstructed_exactly": True,
            "previous_cohort_sha256_chain_verified": True,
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
