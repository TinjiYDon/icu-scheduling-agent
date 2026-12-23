"""Complete large compressed scans, checked cell by cell against exact DP.

This supplementary run measures the compressed algorithm alone. It is not a
paired speed benchmark; the published paired cells remain unchanged.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from time import perf_counter

from benchmark_compression import solve_cell
from verify_research_comparisons import exact_front


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--seconds", type=float, default=2.0)
    args = parser.parse_args()
    raw = args.benchmark.read_bytes()
    data = json.loads(raw)
    selected = {"real90_45", "synthetic120_60", "synthetic240_120"}
    results = []
    for state in data["scenarios"]:
        if state["name"] not in selected:
            continue
        state["zones"] = {int(b): g for b, g in state["zones"].items()}
        exact = exact_front(state["rows"], state["zones"], state["previous"], state["max_moves"])
        if exact != set(map(tuple, state["oracle_front"])):
            raise ValueError("Reference front changed")
        # One relaxed warm-up per scenario, excluded from measured scan.
        solve_cell(state, [len(state["zones"]), 0], "zone", args.seconds)
        cells = []
        certified = set()
        started = perf_counter()
        for e4 in range(len(state["zones"]) + 1):
            eps = [e4, 0]
            cell = solve_cell(state, eps, "zone", args.seconds)
            cell["epsilon"] = eps
            cells.append(cell)
            expected = min((v for v in exact if v[1] <= e4), key=lambda v: (-v[0], v[1], v[2]), default=None)
            if expected is None:
                if cell["status"] != "INFEASIBLE":
                    raise ValueError(f"Unproved infeasible cell {state['name']} {eps}")
            else:
                if cell["status"] != "OPTIMAL" or tuple(cell["f"][i] for i in (1, 4, 5)) != expected:
                    raise ValueError(f"Unproved or incorrect optimum {state['name']} {eps}")
                certified.add(expected)
            if e4 % 20 == 0:
                print(f"{state['name']}: {e4+1}/{len(state['zones'])+1}", flush=True)
        if certified != exact:
            raise ValueError("Incomplete front")
        result = dict(name=state["name"], cells=cells, exact_front=sorted(exact, reverse=True),
                      status_counts=dict(Counter(r["status"] for r in cells)),
                      summed_runtime_seconds=sum(r["runtime_seconds"] for r in cells),
                      scan_wall_seconds=perf_counter() - started, complete=True)
        results.append(result)
        print({k: v for k, v in result.items() if k != "cells"}, flush=True)
    if {r["name"] for r in results} != selected:
        raise ValueError("Missing scenario")
    args.out.write_text(json.dumps(dict(source_sha256=hashlib.sha256(raw).hexdigest(),
        seconds_per_stage=args.seconds, scans=results, independent_cell_check=True), indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
