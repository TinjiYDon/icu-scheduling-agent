"""Build a local, disjoint ICU-only three-lab SOFA profile cohort from MIMIC-IV.

The historical stay end is retained only for simulated service completion. Admission
decisions must not consult it. No clinical identifiers or timestamps are exported.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "mimic-iv-3.1.zip"
SAMPLE = ROOT / "icu-scheduling-archive-work/artifacts/sofa_sample/sofa_sample.json"
WARD_AUDIT = ROOT / "output/icu_case_30_20_20261112/ward_cohort_audit.json"
OUTPUT = ROOT / "output/icu_stability_benchmark/clinical_cohort.json"
HOURS = tuple(range(24, 37, 2))
ITEMS = {
    "51265": ("platelet", "K/uL"),
    "53189": ("platelet", "K/uL"),
    "50885": ("bilirubin", "mg/dL"),
    "53089": ("bilirubin", "mg/dL"),
    "50912": ("creatinine", "mg/dL"),
    "52546": ("creatinine", "mg/dL"),
}
COMPONENTS = ("platelet", "bilirubin", "creatinine")


@dataclass(frozen=True)
class Stay:
    subject: int
    hadm: str
    stay: int
    zone: str
    intime: datetime
    outtime: datetime


@dataclass(frozen=True)
class Event:
    component: str
    chart: datetime
    store: datetime
    value: float


def map_zone(unit):
    """Use the existing mixed-cohort case mapping, with first ICU careunit."""
    unit = unit.lower()
    if "neuro" in unit:
        return "NICU"
    if any(token in unit for token in ("cardiac", "cardiology", "coronary", "ccu", "cvicu")):
        return "CCU"
    if "medical intensive" in unit or "micu" in unit or unit in ("medicine", "hematology/oncology"):
        return "MICU"
    if any(token in unit for token in ("surg", "sicu", "trauma", "vascular", "transplant", "urology")):
        return "SICU"
    return None


def member(archive, suffix):
    matches = [info for info in archive.infolist() if info.filename.endswith(suffix)]
    assert len(matches) == 1
    return matches[0]


def records(archive, info):
    with archive.open(info) as compressed, gzip.GzipFile(fileobj=compressed) as stream:
        yield from csv.reader(io.TextIOWrapper(stream, encoding="utf-8", newline=""))


def excluded_subjects():
    sample_bytes, audit_bytes = SAMPLE.read_bytes(), WARD_AUDIT.read_bytes()
    sample = json.loads(sample_bytes)
    audit = json.loads(audit_bytes)
    archived = {int(row["subject_id"]) for row in sample["stays"]}
    ward = {int(row["subject_id"]) for row in audit["early_subject_candidate_frame"]["patients"]}
    return archived | ward, {
        "archive_file_sha256": hashlib.sha256(sample_bytes).hexdigest(),
        "ward_audit_file_sha256": hashlib.sha256(audit_bytes).hexdigest(),
        "archive_distinct_subjects": len(archived),
        "ward_audit_distinct_subjects": len(ward),
        "excluded_distinct_subjects": len(archived | ward),
    }


def choose_stays(archive, info, excluded, count, stats):
    rows = records(archive, info)
    header = next(rows)
    indices = {name: header.index(name) for name in (
        "subject_id", "hadm_id", "stay_id", "first_careunit", "intime", "outtime"
    )}
    bysubject = {}
    for row in rows:
        stats["icu_stays_scanned"] += 1
        subject = int(row[indices["subject_id"]])
        if subject in excluded:
            stats["icu_stays_in_excluded_subjects"] += 1
            continue
        zone = map_zone(row[indices["first_careunit"]])
        if zone is None:
            stats["unmapped_icu_stays"] += 1
            continue
        if not row[indices["intime"]] or not row[indices["outtime"]]:
            stats["missing_icu_interval"] += 1
            continue
        start = datetime.fromisoformat(row[indices["intime"]])
        end = datetime.fromisoformat(row[indices["outtime"]])
        if end <= start + timedelta(hours=HOURS[0]):
            stats["icu_stays_without_positive_h24_residual"] += 1
            continue
        stay = Stay(subject, row[indices["hadm_id"]], int(row[indices["stay_id"]]), zone, start, end)
        old = bysubject.get(subject)
        if old is None or (stay.intime, stay.stay) < (old.intime, old.stay):
            bysubject[subject] = stay
    stats["eligible_distinct_subjects_all_icu_stays"] = len(bysubject)
    selected = {subject: bysubject[subject] for subject in sorted(bysubject)[:count]}
    assert selected and not set(selected) & excluded
    stats["candidate_distinct_subjects"] = len(selected)
    return selected


def scan_labs(archive, info, stays, stats):
    selected = defaultdict(list)
    rows = records(archive, info)
    header = next(rows)
    subject_col, hadm_col, item_col, chart_col, store_col, value_col, unit_col = (
        header.index(name) for name in (
            "subject_id", "hadm_id", "itemid", "charttime", "storetime", "valuenum", "valueuom"
        )
    )
    max_subject = max(stays)
    previous = 0
    for row in rows:
        stats["lab_prefix_rows_scanned"] += 1
        subject = int(row[subject_col])
        assert previous <= subject, "labevents not ordered by subject_id"
        previous = subject
        if subject > max_subject:
            stats["lab_prefix_stopped_after_selected_subjects"] = 1
            break
        stay = stays.get(subject)
        item = ITEMS.get(row[item_col])
        if stay is None or item is None or row[hadm_col] != stay.hadm:
            continue
        stats["candidate_matching_lab_rows"] += 1
        component, expected_unit = item
        if row[unit_col] != expected_unit:
            stats["excluded_unexpected_lab_unit"] += 1
            continue
        if not row[chart_col] or not row[store_col] or not row[value_col]:
            stats["excluded_missing_lab_fields"] += 1
            continue
        chart = datetime.fromisoformat(row[chart_col])
        store = datetime.fromisoformat(row[store_col])
        value = float(row[value_col])
        if not math.isfinite(value) or value < 0:
            stats["excluded_invalid_lab_value"] += 1
            continue
        if store < chart:
            stats["excluded_store_before_chart"] += 1
            continue
        if not stay.intime < chart <= store <= stay.intime + timedelta(hours=HOURS[-1]):
            stats["excluded_lab_outside_horizon"] += 1
            continue
        if store >= stay.outtime:
            stats["excluded_lab_at_or_after_discharge"] += 1
            continue
        selected[subject].append(Event(component, chart, store, value))
        stats["eligible_lab_rows"] += 1
        if stats["lab_prefix_rows_scanned"] % 1_000_000 == 0:
            print(f"Scanned {stats['lab_prefix_rows_scanned']:,} lab rows", flush=True)
    assert stats["lab_prefix_stopped_after_selected_subjects"] == 1
    rows.close()
    return selected


def score_components(worst):
    return (
        sum(worst["platelet"] < threshold for threshold in (20, 50, 100, 150)),
        sum(worst["bilirubin"] >= threshold for threshold in (1.2, 2, 6, 12)),
        sum(worst["creatinine"] >= threshold for threshold in (1.2, 2, 3.5, 5)),
    )


def score_snapshot(stay, events, hour, stats):
    end = stay.intime + timedelta(hours=hour)
    if end >= stay.outtime:
        return None, "after_discharge"
    start = end - timedelta(hours=24)
    values = defaultdict(list)
    for event in events:
        if start < event.chart <= event.store <= end:
            assert stay.intime < event.chart and end < stay.outtime
            values[event.component].append(event.value)
            stats["lab_evidence_checks"] += 1
    if not all(values[component] for component in COMPONENTS):
        return None, "missing_component"
    worst = {
        "platelet": min(values["platelet"]),
        "bilirubin": max(values["bilirubin"]),
        "creatinine": max(values["creatinine"]),
    }
    components = score_components(worst)
    assert all(0 <= component <= 4 for component in components)
    return sum(components), "observed"


def build_profiles(stays, events, excluded, stats):
    profiles, subjects = [], set()
    for subject, stay in stays.items():
        scores = []
        profile_evidence = Counter()
        for hour in HOURS:
            score, reason = score_snapshot(stay, events[subject], hour, stats)
            if score is None and not scores:
                stats["candidate_missing_h24_complete_score"] += 1
                break
            profile_evidence[reason] += 1
            scores.append(scores[-1] if score is None else score)
        if len(scores) != len(HOURS):
            continue
        assert subject not in subjects and subject not in excluded
        subjects.add(subject)
        residual = (stay.outtime - (stay.intime + timedelta(hours=24))).total_seconds() / 3600
        assert residual > 0 and all(type(score) is int and 0 <= score <= 12 for score in scores)
        profiles.append({
            "profile_id": f"C{len(profiles) + 1:04d}",
            "zone": stay.zone,
            "scores": scores,
            "residual_hours": residual,
        })
        stats.update({f"snapshot_{k}": v for k, v in profile_evidence.items()})
    stats["complete_unique_subjects"] = len(subjects)
    stats["profile_subject_overlap_with_excluded"] = len(subjects & excluded)
    assert len(profiles) == len(subjects)
    assert sum(stats[f"snapshot_{reason}"] for reason in
               ("observed", "after_discharge", "missing_component")) == len(profiles) * len(HOURS)
    return profiles


def source_metadata(info):
    return {"member": info.filename, "zip_crc32": info.CRC,
            "zipped_member_uncompressed_bytes": info.file_size}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--candidate-subjects", type=int, default=2500)
    args = parser.parse_args()
    assert args.candidate_subjects > 0
    stats = Counter()
    excluded, exclusion_metadata = excluded_subjects()
    with zipfile.ZipFile(args.archive) as archive:
        icu = member(archive, "/icu/icustays.csv.gz")
        labs = member(archive, "/hosp/labevents.csv.gz")
        stays = choose_stays(archive, icu, excluded, args.candidate_subjects, stats)
        print(f"Selected {len(stays):,} eligible ICU candidates", flush=True)
        events = scan_labs(archive, labs, stays, stats)
        profiles = build_profiles(stays, events, excluded, stats)
        assert profiles
        metadata = {
            "schema_version": 1,
            "source_archive": args.archive.name,
            "source_members": {"icustays": source_metadata(icu), "labevents": source_metadata(labs)},
            "exclusions": exclusion_metadata,
            "candidate_selection": (
                "First eligible mapped ICU stay (earliest intime, then stay_id) per subject after exclusion, "
                "with outtime strictly after h24; first candidate subjects in ascending subject_id order."
            ),
            "candidate_subject_limit": args.candidate_subjects,
            "clinical_hours": list(HOURS),
            "lab_items": {item: {"component": component, "unit": unit} for item, (component, unit) in ITEMS.items()},
            "score_definition": (
                "Sum of platelet, total bilirubin and creatinine SOFA components (0–12); "
                "min platelet, max bilirubin and max creatinine in (h−24,h] with charttime <= storetime <= h, "
                "and only within the ICU stay while h < outtime. Carry the last complete score forward "
                "when an observation is missing or at/after discharge. Renal scoring uses creatinine alone."
            ),
            "residual_hours_definition": "Historical ICU outtime minus h24 in hours; simulation service outcome only.",
            "limitations": [
                "Bounded complete-case convenience cohort within an ordered prefix, without population-random sampling.",
                "Clinical time is relative to the selected ICU stay; simulated arrivals and ICU capacities are separate.",
                "Mapped preferred service is the first ICU careunit; it is not a recorded simulated request.",
                "Historical durations reflect observed past practice; they cannot establish counterfactual service times.",
                "No raw clinical identifiers or absolute clinical timestamps are exported."
            ],
            "counts": dict(stats),
            "zone_counts": dict(Counter(profile["zone"] for profile in profiles)),
            "h24_score_counts": dict(sorted(Counter(profile["scores"][0] for profile in profiles).items())),
            "validation": {
                "labevents_prefix_sorted_by_subject": True,
                "all_profiles_exactly_one_nonoverlapping_subject": True,
                "all_profiles_have_complete_h24_and_positive_residual": True,
                "all_used_events_within_chart_store_and_stay_limits": True,
                "all_scores_integer_in_0_to_12": True,
            },
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"metadata": metadata, "profiles": profiles}, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(json.dumps(metadata["counts"], ensure_ascii=False), flush=True)
    print(f"Wrote {len(profiles):,} profiles to {args.output}", flush=True)


if __name__ == "__main__":
    main()
