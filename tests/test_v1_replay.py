"""Read-only integration checks with the local V1 research archive."""
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCENARIO = "main_7301001_40_surge_equal"
METHOD = "place300_dyn4"
pytestmark = pytest.mark.skipif(
    not (ROOT.parent / "output/icu_paper_run/lock.json").is_file(),
    reason="Local frozen experiment is not installed",
)


def _run(*flags):
    proc = subprocess.run(
        [sys.executable, "-B", "scripts/v1_replay.py", "--scenario", SCENARIO,
         "--method", METHOD, *flags],
        cwd=ROOT, capture_output=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    for key in (b"profile_id", b"clinical_cdf", b"service_steps", b"subject_id", b"features",
                b"stay_id", b"hadm_id", b"C16P", b"C17P", b":\\\\"):
        assert key not in proc.stdout
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def archive():
    return _run("--archive")


def test_live_decisions_reproduce_archive(archive):
    live = _run()
    assert live["mode"] == "solve" and archive["mode"] == "archive"
    assert live["archive_match"] and archive["archive_match"]
    assert (live["scenario"], live["method"]) == (SCENARIO, METHOD)
    for a, b in zip(live["frames"], archive["frames"], strict=True):
        assert a["assignment"] == b["assignment"]
        assert a["forecast"] == b["forecast"]
    for k in ("moves", "matching_rate", "weighted_wait_h_per_applicant", "moves_per_100_patient_days"):
        assert live["metrics"][k] == pytest.approx(archive["metrics"][k])


def test_patient_conservation_and_budget(archive):
    prev = archive["initial"]
    waiting, seen = set(), set(prev)
    occupied = mismatched = moves = weighted_wait = 0
    assert len(archive["frames"]) == 60 and archive["step_hours"] == 2
    for t, frame in enumerate(archive["frames"]):
        patients, assigned = frame["patients"], frame["assignment"]
        assert frame["t"] == t and len(assigned) == len(set(assigned.values()))
        assert set(assigned.values()) <= archive["zones"].keys()
        arrivals = set(frame["arrivals"])
        assert arrivals.isdisjoint(seen)
        seen |= arrivals
        waiting |= arrivals
        assert set(frame["admissions"]) <= waiting
        waiting.difference_update(frame["admissions"])
        assert waiting == set(frame["waiting"]) and waiting.isdisjoint(assigned)
        assert patients.keys() == assigned.keys() | waiting
        for pid, info in patients.items():
            assert re.fullmatch("P[0-9]{4}", pid)
            assert set(info) == {"zone", "score", "arrival", "initial_score"}
            assert info["arrival"] <= t
        assert prev.keys() - assigned.keys() == set(frame["departures"])
        assert assigned.keys() - prev.keys() == set(frame["admissions"])
        moved = {p for p in prev.keys() & assigned.keys() if prev[p] != assigned[p]}
        assert moved == set(frame["moves"]) and len(moved) <= archive["move_budget"]
        moves += len(moved)
        occupied += len(assigned)
        mismatched += sum(archive["zones"][b] != patients[p]["zone"] for p, b in assigned.items())
        weighted_wait += 2 * sum(1 + patients[p]["score"] / 10 for p in waiting)
        stats = frame["stats"]
        assert stats["cumulative_regret"] <= stats["cumulative_limit"]
        assert stats["total_score_loss"] <= stats["cumulative_loss_limit"]
        prev = assigned
    m = archive["metrics"]
    assert len(seen) - len(archive["initial"]) == archive["application_count"]
    assert m["moves"] == moves
    assert m["moves_per_100_patient_days"] == pytest.approx(2400 * moves / (2 * occupied))
    assert m["matching_rate"] == pytest.approx(1 - mismatched / occupied)
    assert m["weighted_wait_h_per_applicant"] == pytest.approx(weighted_wait / archive["application_count"])


def test_forecast_window(archive):
    zones = set(archive["zones"].values())
    for t, frame in enumerate(archive["frames"]):
        forecast = frame["forecast"]
        assert [r["h"] for r in forecast] == list(range(1, min(3, 59 - t) + 1))
        for row in forecast:
            assert row["arrivals"].keys() == row["releases"].keys() == zones
            assert min(*row["arrivals"].values(), *row["releases"].values()) >= 0
        for z in zones:
            n = sum(archive["zones"][b] == z for b in frame["assignment"].values())
            assert sum(r["releases"][z] for r in forecast) <= n + 1e-9
    # Inside the initial burst the design gives equal probability to the next
    # three individual periods. A cumulative series would double and triple.
    first = archive["frames"][0]["forecast"]
    assert first[0]["arrivals"] == pytest.approx(first[2]["arrivals"])
