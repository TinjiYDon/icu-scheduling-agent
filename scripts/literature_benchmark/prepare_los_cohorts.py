"""Extract disjoint MIMIC-IV LOS cohorts with features available at ICU h24."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import gzip
import hashlib
import json
import math
from pathlib import Path
import time
import zipfile

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as acsv

import prepare_stability_cohort as base
import prepare_pressure_confirmation_cohort as pressure
import prepare_tie_validation_cohort as tie
import prepare_tie_refinement_cohort as refinement
import prepare_waiting_cohort as waiting
import prepare_multistage_cohort as multistage
import prepare_multistage_refinement_cohort as multistage_refinement

OUTPUT = base.ROOT / "output/icu_los_research"
PRIOR = (base.OUTPUT, pressure.OUTPUT, tie.OUTPUT, refinement.OUTPUT,
         waiting.OUTPUT, multistage.OUTPUT, multistage_refinement.OUTPUT)
PREFIXES = ("C", "PC", "TV", "TR", "WO", "MS", "MR", "LOS")
BOUNDARIES = (0, 2500, 5500, 8500, 11500, 14500, 17500, 20500, 23500)

# Names, source units and member IDs cross-checked against d_labitems.
LAB_SPECS = {
    "platelet": ("K/uL", (51265, 53189)),
    "bilirubin": ("mg/dL", (50885, 53089)),
    "creatinine": ("mg/dL", (50912, 52546)),
    "wbc": ("K/uL", (51301, 51755, 51756)),
    "rbc": ("m/uL", (51279,)),
    "hemoglobin": ("g/dL", (51222, 50811, 51640)),
    "hematocrit": ("%", (51221, 51638, 52028)),
    "sodium": ("mEq/L", (50983, 52623)),
    "potassium": ("mEq/L", (50971, 52610)),
    "chloride": ("mEq/L", (50902, 52535)),
    "bicarbonate": ("mEq/L", (50882,)),
    "bun": ("mg/dL", (51006, 52647)),
    "glucose": ("mg/dL", (50931, 52569, 50809)),
    "calcium": ("mg/dL", (50893,)),
    "magnesium": ("mg/dL", (50960,)),
    "phosphate": ("mg/dL", (50970,)),
    "albumin": ("g/dL", (50862, 53085)),
    "lactate": ("mmol/L", (50813, 52442, 53154)),
    "ph": ("units", (50820,)),
    "po2": ("mm Hg", (50821,)),
    "pco2": ("mm Hg", (50818,)),
    "inr": ("", (51237, 51675)),
    "pt": ("sec", (51274, 52921)),
    "ptt": ("sec", (51275, 52923)),
    "alt": ("IU/L", (50861,)),
    "ast": ("IU/L", (50878,)),
    "anion_gap": ("mEq/L", (50868, 52500)),
}
LAB_ITEMS = {item: (name, unit) for name, (unit, items) in LAB_SPECS.items() for item in items}
# Temperature normalized to C, GCS kept as individual numeric component entries.
VITAL_ITEMS = {
    220045: ("hr", "bpm"), 220210: ("rr", "insp/min"),
    220052: ("map", "mmHg"), 220181: ("map", "mmHg"),
    220050: ("sbp", "mmHg"), 220179: ("sbp", "mmHg"),
    220277: ("spo2", "%"), 223761: ("temp", "°F"), 223762: ("temp", "°C"),
    220739: ("gcs_eye", ""), 223900: ("gcs_verbal", ""), 223901: ("gcs_motor", ""),
}
VITAL_LIMITS = {"hr": (1, 300), "rr": (1, 100), "map": (1, 250), "sbp": (1, 350),
                "spo2": (0, 100), "temp": (20, 45), "gcs_eye": (1, 4),
                "gcs_verbal": (1, 5), "gcs_motor": (1, 6)}

def scan_measurements(archive, info, stays, *, vital=False):
    """Read the subject-sorted prefix directly from the archive in bounded batches."""
    stats = Counter()
    units = Counter()
    events = defaultdict(list)
    summaries = defaultdict(dict)
    items = VITAL_ITEMS if vital else LAB_ITEMS
    fields = ["subject_id", "hadm_id", "itemid", "charttime", "storetime", "valuenum", "valueuom"]
    if vital:
        fields.append("stay_id")
    types = {field: pa.string() for field in fields}
    types.update(subject_id=pa.int64(), itemid=pa.int64())
    if vital:
        types["stay_id"] = pa.int64()
    item_ids = pa.array(list(items), type=pa.int64())
    subject_ids = pa.array(list(stays), type=pa.int64())
    max_subject = max(stays)
    previous = 0
    started = time.monotonic()

    with archive.open(info) as compressed, gzip.GzipFile(fileobj=compressed) as stream:
        reader = acsv.open_csv(stream, read_options=acsv.ReadOptions(block_size=16 * 1024 * 1024),
                              convert_options=acsv.ConvertOptions(include_columns=fields, column_types=types))
        for batch_num, batch in enumerate(reader, 1):
            subjects = batch["subject_id"].to_numpy()
            assert subjects[0] >= previous and not (subjects[1:] < subjects[:-1]).any()
            previous = subjects[-1]
            limit = int(np.searchsorted(subjects, max_subject, side="right"))
            stats["prefix_rows"] += limit
            batch = batch.slice(0, limit)
            matched = pc.and_(pc.is_in(batch["itemid"], value_set=item_ids),
                              pc.is_in(batch["subject_id"], value_set=subject_ids))
            batch = batch.filter(matched)
            for row in batch.to_pylist():
                stay = stays[row["subject_id"]]
                if row["hadm_id"] != stay.hadm or (vital and row["stay_id"] != stay.stay):
                    continue
                stats["matching_rows"] += 1
                name, unit = items[row["itemid"]]
                if row["valueuom"] != unit:
                    units[(row["itemid"], row["valueuom"])] += 1
                    stats["unexpected_unit"] += 1
                    continue
                if not row["charttime"] or not row["storetime"] or not row["valuenum"]:
                    stats["missing_fields"] += 1
                    continue
                chart = datetime.fromisoformat(row["charttime"])
                store = datetime.fromisoformat(row["storetime"])
                h24 = stay.intime + timedelta(hours=24)
                if not stay.intime < chart <= store <= stay.intime + timedelta(hours=36):
                    stats["outside_time_window"] += 1
                    continue
                value = float(row["valuenum"])
                if not math.isfinite(value) or value < 0:
                    stats["invalid_values"] += 1
                    continue
                if vital:
                    if row["itemid"] == 223761:
                        value = (value - 32) * 5 / 9
                    lower, upper = VITAL_LIMITS[name]
                    if not lower <= value <= upper:
                        stats["invalid_vital_range"] += 1
                        continue
                elif str(row["itemid"]) in base.ITEMS and store < stay.outtime:
                    events[stay.subject].append(base.Event(name, chart, store, value))
                    stats["eligible_score_rows"] += 1
                if store > h24:
                    stats["after_h24_feature_window"] += 1
                    continue
                assert stay.intime < chart <= store <= h24 < stay.outtime
                stats["eligible_h24_feature_rows"] += 1
                accumulator = summaries[stay.subject]
                key = (chart, store, value)
                previous_measurement = accumulator.get(name)
                if previous_measurement is None:
                    accumulator[name] = (value, value, key)
                else:
                    lo, hi, last = previous_measurement
                    accumulator[name] = (min(lo, value), max(hi, value), max(last, key))
            if batch_num % 64 == 0 or previous > max_subject:
                print(f"{info.filename}: {stats['prefix_rows']:,} rows, "
                      f"{time.monotonic() - started:.1f}s", flush=True)
            if previous > max_subject:
                stats["stopped_at_prefix_boundary"] = 1
                break
    assert stats["stopped_at_prefix_boundary"]
    stats["unexpected_unit_examples"] = [
        {"itemid": item, "unit": unit, "count": count}
        for (item, unit), count in units.most_common(30)
    ]
    return events, summaries, dict(stats)

def read_demographics(archive, patients_info, admissions_info, stays):
    demographics = {}
    rows = base.records(archive, patients_info)
    header = next(rows)
    for row in rows:
        record = dict(zip(header, row))
        subject = int(record["subject_id"])
        stay = stays.get(subject)
        if stay is None:
            continue
        age = int(record["anchor_age"]) + stay.intime.year - int(record["anchor_year"])
        demographics[subject] = {"age": age, "sex": record["gender"]}
    rows = base.records(archive, admissions_info)
    header = next(rows)
    for row in rows:
        record = dict(zip(header, row))
        subject = int(record["subject_id"])
        stay = stays.get(subject)
        if stay is None or record["hadm_id"] != stay.hadm:
            continue
        admit = datetime.fromisoformat(record["admittime"])
        # An administrative admit timestamp after the prediction horizon would be unavailable.
        h24 = stay.intime + timedelta(hours=24)
        assert admit <= h24
        ed_start = datetime.fromisoformat(record["edregtime"]) if record["edregtime"] else None
        ed_end = datetime.fromisoformat(record["edouttime"]) if record["edouttime"] else None
        # Completed ED visits only, verified by the h24 cutoff.
        ed_hours = ((ed_end - ed_start).total_seconds() / 3600
                    if ed_start is not None and ed_end is not None
                    and ed_start <= ed_end <= min(stay.intime, h24) else None)
        demographics[subject].update(
            admission_type=record["admission_type"] or None,
            hospital_days_before_icu=(stay.intime - admit).total_seconds() / 86400,
            ed_hours_before_icu=ed_hours,
        )
    assert len(demographics) == len(stays)
    assert all(len(record) == 5 for record in demographics.values())
    return demographics

def flatten_features(demo, labs, vitals, include_vitals):
    features = dict(demo)
    groups = [("lab", LAB_SPECS, labs)]
    if include_vitals:
        groups.append(("vital", sorted(VITAL_LIMITS), vitals))
    for prefix, names, measurements in groups:
        for name in names:
            values = measurements.get(name)
            lo, hi, last = (values[0], values[1], values[2][2]) if values is not None else (None, None, None)
            features.update({f"{prefix}_{name}_min": lo, f"{prefix}_{name}_max": hi, f"{prefix}_{name}_last": last})
    return features

def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    temp.replace(path)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=base.ARCHIVE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--skip-vitals", action="store_true")
    args = parser.parse_args()
    prior_bytes = [path.read_bytes() for path in PRIOR]
    prior_cohorts = [json.loads(data) for data in prior_bytes]
    prior_hashes = [hashlib.sha256(data).hexdigest() for data in prior_bytes]
    for index, cohort in enumerate(prior_cohorts):
        metadata = cohort["metadata"]
        assert metadata.get("candidate_subject_offset", 0) == BOUNDARIES[index]
        assert metadata["candidate_subject_limit"] == BOUNDARIES[index + 1] - BOUNDARIES[index]
        if index == 1:
            assert metadata["prior_cohort"]["sha256"] == prior_hashes[0]
        elif index >= 2:
            assert [row["sha256"] for row in metadata["prior_cohorts"]] == prior_hashes[:index]
    excluded, exclusions = base.excluded_subjects()
    stats = Counter()
    with zipfile.ZipFile(args.archive) as archive:
        sources = {name: base.member(archive, suffix) for name, suffix in {
            "icustays": "/icu/icustays.csv.gz", "labevents": "/hosp/labevents.csv.gz",
            "patients": "/hosp/patients.csv.gz", "admissions": "/hosp/admissions.csv.gz",
            "d_labitems": "/hosp/d_labitems.csv.gz", "d_items": "/icu/d_items.csv.gz",
            "chartevents": "/icu/chartevents.csv.gz"}.items()}
        source_metadata = {name: base.source_metadata(info) for name, info in sources.items()}
        for cohort in prior_cohorts:
            metadata = cohort["metadata"]
            assert metadata["source_archive"] == args.archive.name
            assert metadata["exclusions"] == exclusions
            assert metadata["clinical_hours"] == list(base.HOURS)
            assert metadata["source_members"] == {name: source_metadata[name] for name in ("icustays", "labevents")}
            assert all(metadata["validation"].values())
        stays = base.choose_stays(archive, sources["icustays"], excluded, BOUNDARIES[-1], stats)
        assert len(stays) == BOUNDARIES[-1]
        ordered = list(stays)
        assert ordered == sorted(ordered)
        print(f"Selected {len(stays)} candidate subjects", flush=True)
        dictionary = {}
        rows = base.records(archive, sources["d_labitems"])
        header = next(rows)
        for row in rows:
            record = dict(zip(header, row))
            item = int(record["itemid"])
            if item in LAB_ITEMS:
                assert record["fluid"] == "Blood"
                dictionary[item] = record["label"]
        assert set(dictionary) == set(LAB_ITEMS)
        vital_dictionary = {}
        rows = base.records(archive, sources["d_items"])
        header = next(rows)
        for row in rows:
            record = dict(zip(header, row))
            item = int(record["itemid"])
            if item in VITAL_ITEMS:
                assert record["linksto"] == "chartevents"
                assert record["unitname"] == VITAL_ITEMS[item][1]
                vital_dictionary[item] = record["label"]
        assert set(vital_dictionary) == set(VITAL_ITEMS)
        demo = read_demographics(archive, sources["patients"], sources["admissions"], stays)
        events, lab_features, lab_scan = scan_measurements(archive, sources["labevents"], stays)
        profiles_by_group = []
        prior_records = []
        complete = set()
        for index, (start, end) in enumerate(zip(BOUNDARIES[:-1], BOUNDARIES[1:])):
            group = {subject: stays[subject] for subject in ordered[start:end]}
            profile_stats = Counter()
            profiles = base.build_profiles(group, events, excluded, profile_stats)
            subjects, reasons = tie.verify_all_snapshots(group, events, profiles)
            assert not complete & subjects and not excluded & subjects
            complete.update(subjects)
            assert len(profiles) + profile_stats["candidate_missing_h24_complete_score"] == end - start
            assert all(profile_stats[key] == count for key, count in reasons.items())
            for num, profile in enumerate(profiles, 1):
                profile["profile_id"] = f"{PREFIXES[index]}{num:04d}"
            if index < len(PRIOR):
                assert profiles == prior_cohorts[index]["profiles"], f"Cohort {index + 1} failed reconstruction"
                assert len(profiles) == prior_cohorts[index]["metadata"]["counts"]["complete_unique_subjects"]
            profiles_by_group.append(list(zip((subject for subject in group if subject in subjects), profiles)))
            prior_records.append({
                "candidate_rank_start": start + 1, "candidate_rank_end": end,
                "complete": len(profiles), "incomplete": end - start - len(profiles),
                "exact_previous_reconstruction": True if index < len(PRIOR) else None,
                "previous_sha256": prior_hashes[index] if index < len(PRIOR) else None,
            })
            print(f"Cohort {index + 1}: {len(profiles)} complete, {end-start-len(profiles)} incomplete", flush=True)
        assert sum(len(group) for group in profiles_by_group[:6]) == 7456
        assert len(profiles_by_group[6]) == 1297
        assert len(complete) == sum(len(group) for group in profiles_by_group)

        vital_features = {}
        vital_scan = None
        if not args.skip_vitals:
            _, vital_features, vital_scan = scan_measurements(archive, sources["chartevents"], stays, vital=True)

    names = ("train_profiles", "dev_profiles", "sealed_test_profiles")
    splits = (sum(profiles_by_group[:6], []), profiles_by_group[6], profiles_by_group[7])
    metadata = {
        "schema_version": 1, "source_archive": args.archive.name,
        "source_members": source_metadata, "exclusions": exclusions,
        "selection": "Original candidate frame (ascending subject ID, earliest eligible mapped stay per subject); disjoint rank splits; not calendar-chronological.",
        "clinical_hours": list(base.HOURS), "groups": prior_records,
        "selection_counts": dict(stats), "lab_scan": lab_scan, "vital_scan": vital_scan,
        "lab_items": {item: {"label": dictionary[item], "feature": name, "unit": unit}
                      for item, (name, unit) in LAB_ITEMS.items()},
        "vital_items": {item: {"label": vital_dictionary[item], "feature": name, "unit": unit}
                        for item, (name, unit) in VITAL_ITEMS.items()} if not args.skip_vitals else {},
        "feature_cutoff": "Frozen at h24 with strict ICU intime < charttime <= storetime <= h24; same selected admission or ICU stay. Missing measurements remain null. Last measurement by charttime then storetime then numeric value (deterministic tie). Temperature F converted to C; GCS recorded numeric components; no arterial specimen filter for blood gas labs.",
        "duration_label": "Historical residual ICU LOS at h24; outcome only.",
        "clinical_scores": "Exact existing 3-component SOFA sequence; only scores[0] admissible in frozen LOS feature set.",
        "disjoint_subjects": True, "original_exclusions_applied": True,
        "uses_no_post_h24_predictors": True,
    }
    common_keys = None
    for name, split in zip(names, splits):
        profiles = []
        coverage = Counter()
        for subject, profile in split:
            features = flatten_features(demo[subject], lab_features.get(subject, {}),
                                        vital_features.get(subject, {}), not args.skip_vitals)
            keys = set(features)
            if common_keys is None:
                common_keys = keys
            assert keys == common_keys
            assert all(value is None or isinstance(value, str) or math.isfinite(value) for value in features.values())
            coverage.update(key for key, value in features.items() if value is not None)
            profiles.append({**profile, "features": features})
        for feature in ("lab_platelet_min", "lab_bilirubin_max", "lab_creatinine_max"):
            assert coverage[feature] == len(profiles)
        split_metadata = {"split": name, "profiles": len(profiles),
                          "feature_nonmissing_counts": {key: coverage[key] for key in sorted(common_keys)},
                          "feature_keys": sorted(common_keys),
                          "clinical_hours": list(base.HOURS)}
        write_json(args.output / f"{name}.json", {"metadata": split_metadata, "profiles": profiles})
        print(f"{name}: wrote {len(profiles)} profiles with {len(common_keys)} features", flush=True)
    metadata["files"] = {name: {"sha256": hashlib.sha256((args.output / f"{name}.json").read_bytes()).hexdigest(),
                                "count": len(split)} for name, split in zip(names, splits)}
    write_json(args.output / "cohort_audit.json", metadata)

if __name__ == "__main__":
    main()
