"""Local V1 replay and evidence facade for Streamlit. No clinical database writes."""
from __future__ import annotations

from collections import defaultdict
import csv
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT.parent / "output" / "icu_paper_run"
DEFAULT = "main_7301001_40_surge_equal"
MAIN = "place300_dyn4"
METHODS = {
    MAIN: "V1 多阶段优化", "exact_default": "单步压力策略",
    "clinical_locked_48": "固定名单临床前瞻", "exact_penalty": "高分换床惩罚",
    "risk_face_all": "原风险策略", "score_greedy": "病情优先贪心",
    "vanc": "Vanc 点预测", "hifo": "HIFO 鲁棒规划",
    "oreilly": "O’Reilly 固定规则", "adp": "O’Reilly 近似动态规划",
}
FIELDS = ("moves_per_100_patient_days", "weighted_wait_h_per_applicant", "matching_rate",
          "current_high_matching_rate", "current_high_move_rate", "low_p90_wait_h",
          "mean_wait_h", "moves", "pending_at_end", "p90_wait_h")
CASE = re.compile(r"(?:main|replication)_[0-9]{7}_(?:40|80)_(?:high|surge)_equal")
# Clinically derived feature files and trace paths must never cross the UI boundary.
def _csv(name):
    with (RESULTS / name).open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def aggregate(rows, *, include_pairs=False):
    """Validate paired scenarios before aggregating. Rates are scene means, not totals."""
    manifest = {}
    records = defaultdict(dict)
    for row in rows:
        b, m, k = row["block"], row["method"], row["id"]
        if b not in ("main", "replication") or m not in METHODS:
            continue
        meta = {key: row[key] for key in ("block", "seed", "beds", "level", "layout", "digest")}
        if (not CASE.fullmatch(k) or k != '_'.join(list(meta.values())[:-1])
                or manifest.setdefault(k, meta) != meta or m in records[k]):
            raise ValueError("场景配对信息不一致，无法汇总。")
        values = {f: float(row[f]) for f in FIELDS}
        if not all(math.isfinite(x) for x in values.values()):
            raise ValueError("指标包含缺失或非有限值。")
        records[k][m] = values
    groups = defaultdict(list)
    for k, info in manifest.items():
        if records[k].keys() != METHODS.keys():
            raise ValueError("场景缺少对照方法，无法配对。")
        for beds in ('0', info['beds']):
            for level in ('all', info['level']):
                groups[f"{info['block']}:{beds}:{level}"].append(k)
    return {
        "cases": sorted(manifest),
        "methods": METHODS,
        **({"pairs": dict(records)} if include_pairs else {}),
        "groups": {key: {"n": len(ids), "values": {
            m: {f: statistics.fmean(records[k][m][f] for k in ids) for f in FIELDS}
            for m in METHODS}} for key, ids in groups.items()},
    }


def _verify_source(rows):
    """Check each reported value against the corresponding frozen simulation."""
    index = {(r["id"], r["method"]): r for r in rows
             if r["block"] in ("main", "replication") and r["method"] in METHODS}
    for block in ("main", "replication"):
        with (RESULTS / f"{block}.jsonl").open(encoding="utf-8") as records:
            for record in map(json.loads, records):
                if record["method"] not in METHODS:
                    continue
                row = index.pop((record["id"], record["method"]), None)
                if (not row or record["block"] != block or row["block"] != block
                        or row["digest"] != record["digest"]
                        or any(not math.isclose(float(row[k]), record["metrics"][k],
                                                abs_tol=1e-10, rel_tol=1e-10) for k in FIELDS)):
                    raise ValueError("配对指标与原始实验记录不一致。")
    if index:
        raise ValueError("缺少对应的原始实验记录。")


def evidence(*, include_pairs=False):
    rows = _csv("paired_scenarios.csv")
    book = aggregate(rows, include_pairs=include_pairs)
    _verify_source(rows)
    if (len(book["cases"]) != 288 or DEFAULT not in book["cases"]
            or book["groups"]["main:0:all"]["n"] != 192):
        raise ValueError("缺少完整的 C16 / C17 结果。")
    timings = defaultdict(dict)
    for row in _csv("speed_pairs.csv"):
        reps, rep = timings[row['id']], int(row['rep'])
        if rep in reps:
            raise ValueError("速度记录存在重复。")
        reps[rep] = row
    if len(timings) != 48 or any(set(x) != {0,1,2} for x in timings.values()):
        raise ValueError("速度实验缺少场次或重复。")
    saved = json.loads((RESULTS/"speed_summary.json").read_text(encoding="utf-8-sig"))
    if (saved["n"], saved["ticks"], saved["repeats"], saved["match"]) != (48,2880,3,True):
        raise ValueError("计时实验规模或床号一致性未通过核对。")
    speeds = {k: saved[k] for k in ("n","ticks","repeats","match","speed","versus_previous")}
    speeds["times"] = {}
    for key in ("original","previous","single","parallel"):
        t = sum(statistics.median(float(r[key]) for r in reps.values()) for reps in timings.values())
        if not math.isclose(t, saved['times'][key], abs_tol=1e-5):
            raise ValueError("计时记录与已封存的统计不匹配。")
        speeds["times"][key] = t
    for key, t in speeds["times"].items():
        if t <= 0 or not math.isclose(speeds["times"]["original"] / t, saved["speed"][key]["ratio"]):
            raise ValueError("加速比与计时记录不一致。")
    if not math.isclose(speeds["times"]["previous"]/speeds["times"]["single"],
                        speeds["versus_previous"]["ratio"]):
        raise ValueError("前版加速比与计时记录不一致。")
    book["speed"] = speeds
    risk = json.loads((RESULTS/"versus_risk.json").read_text(encoding="utf-8-sig"))
    book['ci'] = {}
    for block in ('main','replication'):
        metrics = risk[block][MAIN]['metrics']
        book['ci'][block] = {}
        for key in ('moves_per_100_patient_days','current_high_move_rate','current_high_matching_rate','low_p90_wait_h'):
            x = metrics[key]
            means = book['groups'][block+':0:all']['values']
            relative = key in ('moves_per_100_patient_days','current_high_move_rate')
            if (x["unit"] != ("ratio" if relative else "diff")
                    or not math.isclose(x['model'], means[MAIN][key], abs_tol=1e-7)
                    or not math.isclose(x['ref'], means['risk_face_all'][key], abs_tol=1e-7)
                    or not math.isfinite(x["lower"]) or not math.isfinite(x["upper"])
                    or x["lower"] > x["upper"]):
                raise ValueError("区间与逐场数据不一致。")
            # Reduction is a decreasing function of the measured rate ratio.
            book['ci'][block][key] = (
                [100*(1-x['upper']), 100*(1-x['lower'])] if relative
                else [x['lower'], x['upper']]
            )
    return book


def check_frame(frame, prev, waiting, zones):
    beds = frame["assignment"]
    released = set(frame["departures"])
    kept = set(prev) - released
    queue = set(frame["waiting"])
    new = set(beds) - kept
    if not (released <= set(prev) and kept <= set(beds)
            and set(beds.values()) <= set(zones) and len(set(beds.values())) == len(beds)
            and new == set(frame['admissions'])
            and set(frame["moves"]) == {pid for pid in kept if beds[pid] != prev[pid]}
            and not queue.intersection(beds) and set(frame["patients"]) == set(beds) | queue
            and set(frame["arrivals"]).isdisjoint(set(prev) | waiting)
            and new | queue == waiting | set(frame["arrivals"])):
        raise ValueError("回放中的床位、候床或流转记录不一致。")


def validate_run(result, scenario, method, archive):
    if (result["scenario"] != scenario or result["method"] != method or
            result["mode"] != ("archive" if archive else "solve") or
            len(result["frames"]) != 60 or len(result["zones"]) != result["beds"]):
        raise ValueError("回放版本或时间范围错误。")
    previous, waiting = result["initial"], set()
    for t, frame in enumerate(result["frames"]):
        if frame["t"] != t:
            raise ValueError("回放期次不连续。")
        check_frame(frame, previous, waiting, result["zones"])
        previous, waiting = frame["assignment"], set(frame["waiting"])
    if sum(len(f["moves"]) for f in result["frames"]) != result["metrics"]["moves"]:
        raise ValueError("逐期换床与全场总数不符。")


def solve(scenario, method, *, choices, archive=False, timeout=300):
    if (not isinstance(scenario,str) or not CASE.fullmatch(scenario) or scenario not in choices
            or not isinstance(method,str) or method not in METHODS):
        raise ValueError("请选择已登记的场景及方法。")
    # Research programs use flat imports and module globals. Isolate them from Streamlit,
    # other sessions, and the engineering application's optimiser configuration.
    cmd = [os.environ.get("ICU_V1_PYTHON") or sys.executable, "-B",
           str(ROOT/"scripts"/"v1_replay.py"), "--scenario", scenario, "--method", method]
    if archive:
        cmd.append("--archive")
    start = perf_counter()
    try:
        result = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=timeout,
                                env=dict(os.environ, PYTHONUTF8="1",PYTHONIOENCODING="utf-8",PYTHONOPTIMIZE=""))
    except subprocess.TimeoutExpired as exc:
        raise ValueError("此次求解已超时。请先读取存档，或选用 40 床场景。") from exc
    if result.returncode:
        msg = result.stderr.decode("utf8",errors="replace")
        missing = re.search(r"No module named '([\w.]+)'",msg)
        if missing:
            raise ValueError(f"研究环境缺少 {missing[1]}，请检查 ICU_V1_PYTHON。")
        raise ValueError("运行失败。请检查本地研究数据、封存校验与求解环境，详见工作台说明。")
    data = json.loads(result.stdout)
    validate_run(data,scenario,method,archive)
    data["elapsed"] = round(perf_counter()-start,2)
    return data
