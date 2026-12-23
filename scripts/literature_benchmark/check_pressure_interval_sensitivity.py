"""Check closeness of bootstrap noninferiority bounds using more draws and t bounds."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from scipy.stats import t


OUT = Path(__file__).resolve().parents[3]/"output"/"icu_pressure_confirmation"


def load(name):
    return json.loads((OUT/name).read_text(encoding="utf-8"))


def check(stats):
    v = stats["weighted_wait_h_per_applicant"]
    values = np.array([x for _,x in sorted(v["seed_differences"].items())])
    n = len(values)
    rng = np.random.default_rng(20261220)
    draws = rng.integers(0,n,size=(250000,n))
    bound = float(np.quantile(values[draws].mean(axis=1),.95))
    t_bound = float(values.mean()+t.ppf(.95,n-1)*values.std(ddof=1)/np.sqrt(n))
    return dict(seed_clusters=n,predeclared_10000_upper_95=v["upper_95"],bootstrap_250000_upper_95=bound,
                paired_t_upper_95=t_bound,margin=.10,
                all_three_within_margin=max(v["upper_95"],bound,t_bound)<=.10)


def main():
    s = load("statistics.json")["confirmation"]["statistics"]["comparisons_to_current"]["pressure_queue"]
    g = load("exact_rolling.json")["against_original_model"]
    result = dict(primary_cp_sat=check(s),secondary_grouped_rolling=check(g),
                  scope="Additional interval sensitivity only; original 10,000 draws and prespecified formal primary remain unchanged.")
    (OUT/"interval_sensitivity.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    print(json.dumps(result,indent=2))


if __name__=="__main__":
    main()
