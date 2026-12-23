"""Local prespecification for the 14th cohort. Run once, before preparation."""
from pathlib import Path
import json
from datetime import datetime, timezone
from recourse_archive import ARCHIVE, BASE, sha, load, ROOT

OUT=ROOT/"icu_joint_windows"
HERE=Path(__file__).parent


def protocol():
    prior=load(ARCHIVE/"protocol.json")
    files=set(prior["source_sha256"])|{x+".py" for x in
            ("recourse_archive","joint_window_model","joint_window_policy","joint_certify",
             "run_joint_windows","run_joint_online","prepare_joint_cohort","freeze_joint_protocol",
             "run_proactive_refinement","run_transfer_risk","clinical_los_model","evaluation",
             "analyze_equity_groups","analyze_first_placement","proactive_refinement_policy")}
    return dict(history=sha(ARCHIVE/"protocol.json"),baseline=BASE,
        source_sha256={n:sha(HERE/n) for n in sorted(files)},
        development={n:sha(OUT/n) for n in ("certified.jsonl","expanded.jsonl")},
        test_ranks=[38501,41500],step_hours=2,horizon=60,
        designs=dict(equal=[[40,80],list(range(410701,410725)),"equal",["surge"]],
                     proportional=[[80],list(range(420701,420709)),"proportional",["surge"]]),
        primary="chance",other_online=["immediate","recall"],offline=["fixed","timing","return","joint","first_only","joint_first"],
        primary_population="equal, mean of scenario rates; proportional sensitivity separately",
        bootstrap=dict(unit="paired seed with all bed sizes",repetitions=50000,seed=834157,
                       report="percentile 95% two-sided, upper/lower one-sided 95%"),
        gates=dict(move_rate_reduction_min=.05,move_rate_difference_upper95_strict=0,
                   current_high_move_rate_max_delta=0,unprotected_move_rate_max_delta=0,
                   current_high_matching_rate_min_delta=-.005,admission_rate_min_delta=-.01,
                   ordinary_mean_wait_h_max_delta=.1,weighted_wait_h_per_applicant_max_delta=.1),
        safeguards="point estimates except specified CI; also report one-sided uncertainty, individual delays censored at horizon, lost and gained admissions and direct exchanges exceeding four hours; no hard time guarantee",
        caution="simulated demand, historical clinical profiles; oracle variants diagnostic only")


if __name__=="__main__":
    assert not (OUT/"independent"/"sealed_test_profiles.json").exists()
    document=protocol()
    with (OUT/"protocol.json").open("x",encoding="utf8") as f:
        json.dump(dict(frozen_at=datetime.now(timezone.utc).isoformat(),**document),f,indent=2)
    print(sha(OUT/"protocol.json"))

