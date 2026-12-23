"""Paired cluster bootstrap, individual burdens and forecast ranking diagnostics."""
import csv
from collections import Counter
import json
from pathlib import Path
import sys
import numpy as np
from scipy.stats import rankdata

from recourse_archive import ROOT,load,sha

OUT = ROOT/"icu_ward_competition"
HERE = Path(__file__).parent
RATE = "moves_per_100_patient_days"
KEYS = [RATE,"current_high_move_rate","unprotected_move_rate","current_high_matching_rate",
        "unprotected_matching_rate","ordinary_mean_wait_h","weighted_wait_h_per_applicant",
        "admission_rate","matching_rate","high_mean_wait_h","high_new_first_match_rate",
        "ordinary_p90_wait_h","all_new_first_match_rate","protected_matching_rate","protected_move_rate"]
NAMES = dict(base="原模型",guarded_status="固定逐人匹配并计入供需和风险",
             no_survival="移除个人存留与时长项",no_shortage="移除未来病区缺床项",
             guarded="允许按组选择回区人选",marginal_free="按边际缺床风险选择回区人选")
GROUPS = dict(main="等容量极高负荷",proportional="比例容量极高负荷",high="等容量高负荷",
              small="等容量极高负荷40床",large="等容量极高负荷80床")


def discrimination(examples):
    labels = np.array([e[1]=="lateral" for e in examples],dtype=int)
    n1 = int(labels.sum())
    n0 = len(examples)-n1
    def auc(column):
        if not n0 or not n1:
            return None
        scores = [x[column] for x in examples]
        ranking = rankdata(scores)
        return (float(ranking@labels)-n1*(n1+1)/2)/(n1*n0)
    return dict(decisions=len(examples),lateral=n1,return_events=sum(x[1]=="return" for x in examples),
                supply_auc=auc(2),risk_auc=auc(3))


def forecasts(rows):
    errors = Counter()
    examples = []
    for row in rows:
        errors.update(row["errors"])
        examples.extend(row["examples"])
    if not examples:
        return None
    mae = {2*h:dict(projected=errors[f"future_{h}"]/errors[f"count_{h}"],
                    unchanged=errors[f"carry_{h}"]/errors[f"count_{h}"]) for h in (1,3,6,12)}
    return dict(capacity_mae=mae,all=discrimination(examples),
                new=discrimination([x for x in examples if not x[0]]),
                after_move=discrimination([x for x in examples if x[0]]))


def summary(rows,protocol):
    seeds = sorted({r["seed"] for r in rows})
    clusters = [[r for r in rows if r["seed"]==seed] for seed in seeds]
    assert len(set(map(len,clusters)))==1
    m = len(clusters)
    draws = np.random.default_rng(protocol["bootstrap_seed"]).integers(0,m,(protocol["reps"],m))
    counts = np.zeros((len(draws),m),dtype=float)
    np.add.at(counts,(np.arange(len(draws))[:,None],draws),1.)
    counts /= m
    def values(name):
        return np.array([[[r["stats"][name]["metrics"][k] for k in KEYS] for r in group]
                         for group in clusters],dtype=float).mean(axis=1)
    baseline = values("base")
    baseline_rate = counts@baseline[:,0]
    methods = {}
    for name in rows[0]["stats"]:
        array = values(name)
        delta = array-baseline
        sample = counts@delta
        ci = np.quantile(sample,[.025,.975],axis=0)
        obj = {k:dict(mean=float(array[:,i].mean()),delta=float(delta[:,i].mean()),
                      ci95=ci[:,i].tolist()) for i,k in enumerate(KEYS)}
        gain = -float(delta[:,0].mean()/baseline[:,0].mean())
        distribution = -sample[:,0]/baseline_rate
        totals = Counter()
        for row in rows:
            totals.update(row["stats"][name]["counts"])
        total = sum(r["stats"][name]["metrics"]["moves"] for r in rows)
        assert total==totals["lateral"]+totals["home"]
        diffs = np.array([r["stats"][name]["metrics"]["moves"]-r["stats"]["base"]["metrics"]["moves"] for r in rows])
        methods[name] = dict(total=total,metrics=obj,gain=gain,ci95=np.quantile(distribution,[.025,.975]).tolist(),
                             lower95=float(np.quantile(distribution,.05)),counts=dict(totals),
                             better=int((diffs<0).sum()),same=int((diffs==0).sum()),worse=int((diffs>0).sum()),
                             changed=sum(bool(r["stats"][name]["counts"]["different_wards"]) for r in rows),
                             changed_clusters=int((delta[:,0]!=0).sum()),
                             different_from_primary=sum(r["action_differences"].get(name,0) for r in rows) if name!="base" else None)
    candidate = methods[protocol["primary"]]
    point = candidate["metrics"]
    safe = all(candidate["counts"].get(k,0)==0 for k in
               ("match_status_changes","repairs","locked_excess","allowance_excess","cumulative_excess","same_state_ties"))
    return dict(n=len(rows),clusters=m,methods=methods,safeguards=safe,
                group_move_nonincrease=all(point[k]["delta"]<=1e-12 for k in
                                          ("current_high_move_rate","unprotected_move_rate")),
                diagnostics=forecasts(rows),replayed=sum(x["replayed"] for x in rows))


def main():
    protocol = load(OUT/"protocol.json")
    phases = sys.argv[1:] or ["development","confirmation"]
    for phase in phases:
        path = OUT/(phase+"_audit.json")
        source = load(path)
        assert source["verified"]==sha(OUT/(phase+".jsonl"))
        assert source["protocol"]==sha(OUT/"protocol.json")
        assert source["verifier"]==sha(HERE/"verify_ward_competition.py")
        assert source["audit"]==sha(HERE/"audit_ward_policy.py")
        rows = source["rows"]
        groups = {group:[r for r in rows if r["group"]==group] for group in ("main","high","proportional")}
        groups.update(small=[r for r in groups["main"] if r["beds"]==40],
                      large=[r for r in groups["main"] if r["beds"]==80])
        results = {g:summary(part,protocol) for g,part in groups.items() if part}
        candidate = protocol["primary"]
        main_result = results["main"]["methods"][candidate]
        checks = dict(main_point=main_result["gain"]>=protocol["target"],
                      lower95=main_result["lower95"]>=protocol["target"],
                      sizes_and_sensitivities=all(x["methods"][candidate]["gain"]>=protocol["target"] for x in results.values()),
                      safeguards=all(x["safeguards"] for x in results.values()),
                      group_moves=all(x["group_move_nonincrease"] for x in results.values()))
        report = dict(source=sha(path),analyzer=sha(Path(__file__)),phase=phase,checks=checks,
                      success=all(checks.values()),groups=results,trajectories=source["trajectories"])
        (OUT/(phase+"_summary.json")).write_text(json.dumps(report,indent=2,allow_nan=False),encoding="utf8")
        with (OUT/(phase+"_table.csv")).open("w",encoding="utf-8-sig",newline="") as f:
            writer = csv.writer(f)
            writer.writerow("场景 规则 场景数 事件种子数 换床总次数 每百患者日换床 换床率降幅% 降幅双侧95%下限% 降幅双侧95%上限% 降幅单侧95%下限% 高分组换床率 普通组换床率 高分匹配% 普通匹配% 普通平均等待小时 加权等待小时 全体匹配% 收治率% 临时区间换床 回首选区 二次及以后换床 新增换床人次 减少换床人次 个人新增错配小时 较少场次 持平场次 较多场次".split())
            for group,info in results.items():
                for name,method in info["methods"].items():
                    values = method["metrics"]
                    counts = method["counts"]
                    writer.writerow([GROUPS[group],NAMES[name],info["n"],info["clusters"],method["total"],
                                     round(values[RATE]["mean"],7),*[round(v*100,6) for v in
                                     (method["gain"],*method["ci95"],method["lower95"])],
                                     *[round(values[k]["mean"]*(100 if k.endswith("matching_rate") or k=="admission_rate" else 1),7)
                                       for k in [*KEYS[1:7],"matching_rate","admission_rate"]],
                                     *[counts.get(k,0) for k in ("lateral","home","repeated_moves","more_moves","less_moves","extra_mismatch_hours")],
                                     method["better"],method["same"],method["worse"]])
                p = info["methods"][candidate]
                print(phase,group,info["methods"]["base"]["total"],p["total"],round(100*p["gain"],3),
                      [round(100*n,3) for n in p["ci95"]],round(100*p["lower95"],3),info["safeguards"])
        print(checks)


if __name__=="__main__":
    main()

