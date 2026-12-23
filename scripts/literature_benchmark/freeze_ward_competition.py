"""Local protocol for the fifteenth cohort. Freeze before extracting any new records."""
from datetime import datetime,timezone
import json
from pathlib import Path
from dataclasses import asdict

from recourse_archive import ARCHIVE,BASE,sha,load
from ward_competition_data import HERE,OUT,PRIOR
from ward_return_policy import OPTIONS


def specification():
    previous = load(PRIOR/"protocol.json")
    assert sha(ARCHIVE/"protocol.json")==previous["history"]
    assert all(sha(HERE/n)==h for n,h in previous["source_sha256"].items())
    sources = set(previous["source_sha256"]) | {n+".py" for n in
        ("ward_competition","ward_return_policy","ward_competition_data","run_ward_development",
         "prepare_competition_cohort","freeze_ward_competition","ward_recourse","run_joint_confirmation")}
    candidates = ["guarded_status","no_survival","no_shortage","guarded","marginal_free"]
    return dict(
        sources={n:sha(HERE/n) for n in sorted(sources)},
        development={f:sha(OUT/f) for f in ("first_diagnostic.jsonl","development.jsonl")},
        history=sha(PRIOR/"protocol.json"),old_cohort=sha(PRIOR/"independent"/"cohort_audit.json"),
        test_ranks=[41501,44500],baseline=BASE,primary="guarded_status",
        variants={name:asdict(OPTIONS[name]) for name in candidates},
        selection="Exploratory best main move-rate among all tested strict-status, no failed cases, both severity move rates nonincreasing. Full risk retained on tie with ablation. Proportional harm known in development.",
        groups={
            "main":[[40,80],list(range(430801,430849)),"equal",["surge"]],
            "proportional":[[80],list(range(440801,440817)),"proportional",["surge"]],
            "high":[[40,80],list(range(450801,450813)),"equal",["high"]]},
        study="Mean scene rate 1200 R/occupied periods. Paired event seeds grouped over both sizes, 50000 percentile bootstrap samples, RNG 715401. Ratio of means; one-sided 95% lower bound for relative reduction and two-sided 95% intervals. Seed clusters condition on this cohort.",
        target=.05,bootstrap_seed=715401,reps=50000,
        success="Primary relative reduction and its one-sided lower 95% bound at least 5%. Both main bed sizes and both sensitivity populations show at least 5% point reduction. Exact individual service starts, exact per-period match status, bed feasibility, no repair, no increase in high or ordinary move rates. Also audit reference priority, mismatch ceilings and tie identities.",
        diagnostics="Ablations and freer variants descriptive. Report repeat events, individual increases, and monitoring of temporary placement risk for next 12 periods in baseline using only root information; distinguish risk ranking from allocation gains.",
        horizon=60,hours=2)


if __name__=="__main__":
    assert not (OUT/"independent"/"sealed_test_profiles.json").exists()
    cfg = specification()
    with (OUT/"protocol.json").open("x") as f:
        json.dump(dict(frozen_at=datetime.now(timezone.utc).isoformat(),**cfg),f,indent=2)
    print(sha(OUT/"protocol.json"))

