"""Supplementary event-cluster interval checks without changing the frozen decision."""
import argparse
import json
from pathlib import Path

import numpy as np
from scipy.stats import t


ROOT=Path(__file__).resolve().parents[3]/"output"


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--refinement",action="store_true")
    parser.add_argument("--certified",action="store_true")
    args=parser.parse_args()
    directory=ROOT/("icu_tie_refinement" if args.refinement else "icu_tie_optimization")
    stem="certified_confirmation_statistics.json" if args.certified else "confirmation_statistics.json"
    data=json.loads((directory/stem).read_text(encoding="utf-8"))
    stats=data["high_load_comparisons"]["exact_default"]
    result={}
    for metric,name in (("weighted_wait_h_per_applicant","高负荷加权等待差h"),("moves_per_100_patient_days","高负荷换床率差")):
        row=stats[metric]
        values=np.array([v for _,v in sorted(row["seed_differences"].items())])
        n=len(values)
        rng=np.random.default_rng(20261221)
        sample=rng.integers(0,n,size=(250000,n))
        result[name]=dict(predeclared_upper=row["upper_95"],more_draws_upper=float(np.quantile(values[sample].mean(axis=1),.95)),
                          t_upper=float(values.mean()+t.ppf(.95,n-1)*values.std(ddof=1)/np.sqrt(n)),seed_clusters=n)
    output="certified_interval_sensitivity.json" if args.certified else "interval_sensitivity.json"
    (directory/output).write_text(json.dumps(result,indent=2,ensure_ascii=False),encoding="utf-8")
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()
