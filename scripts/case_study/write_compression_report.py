"""Summarize the audited paired efficiency benchmark and create plot artifacts."""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median


def read_verified(path, audit_path):
    raw = path.read_bytes()
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    if audit["status"] != "passed" or audit["results_sha256"] != hashlib.sha256(raw).hexdigest():
        raise ValueError(f"Audit result does not match {path}")
    return json.loads(raw), audit


def table(headers, rows):
    return "\n".join(["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"] +
                     ["| " + " | ".join(map(str, row)) + " |" for row in rows])


def groups(data):
    grouped = defaultdict(dict)
    for run in data["runs"]:
        grouped[(run["scenario"], run["mode"], tuple(run["epsilon"]), run["rep"])][run["form"]] = run
    return grouped


def summarize(pairs):
    bed = [p["bed"] for p in pairs]
    zone = [p["zone"] for p in pairs]
    proved = [(a, b) for a, b in zip(bed, zone) if a["status"] == b["status"] == "OPTIMAL"]
    speedups = [a["runtime_seconds"] / b["runtime_seconds"] for a, b in proved]
    fields = ("runtime_seconds", "model_build_seconds", "solve_seconds", "reconstruction_seconds")
    return dict(n=len(pairs), bed_counts=dict(Counter(r["status"] for r in bed)),
                zone_counts=dict(Counter(r["status"] for r in zone)),
                bed_medians={k: median(r[k] for r in bed) for k in fields},
                zone_medians={k: median(r[k] for r in zone) for k in fields},
                bed_elapsed=sum(r["runtime_seconds"] for r in bed),
                zone_elapsed=sum(r["runtime_seconds"] for r in zone),
                bed_vars=bed[0]["n_variables"], zone_vars=zone[0]["n_variables"],
                bed_constraints=bed[0]["n_constraints"], zone_constraints=zone[0]["n_constraints"],
                both_optimal=len(proved), speedup_median=median(speedups) if speedups else None,
                speedup_range=[min(speedups), max(speedups)] if speedups else None,
                speedup_zone_faster=sum(r > 1 for r in speedups))


def status_label(counts):
    return "/".join(str(counts.get(k, 0)) for k in ("OPTIMAL", "INFEASIBLE", "FEASIBLE", "UNKNOWN"))


def seconds(value):
    return f"{value:.3f}"


def speed(value):
    return f"{value:.2f}×" if value is not None else "—"


def front_text(front):
    return "、".join(f"({w/1000:.1f},{d},{m})" for w, d, m in front)


LABELS = {"reference_30_20": "原30/20", "rolling_T8_M2": "原T8 M2", "rolling_T12_M2": "原T12 M2",
          "real40_20_s42": "真实40/20-s42", "real40_20_s43": "真实40/20-s43", "real40_20_s44": "真实40/20-s44",
          "real60_30": "真实60/30", "real60_40": "真实60/40", "real90_45": "真实90/45",
          "real_rolling57_30_M0": "真实滚动57/30 M0", "real_rolling57_30_M2": "真实滚动57/30 M2",
          "synthetic120_60": "合成120/60", "synthetic240_120": "合成240/120"}


def render(main, audit, ordered, ordered_audit, cohort, large):
    main_pairs, ordered_pairs = groups(main), groups(ordered)
    scenarios = main["scenarios"]
    out = []
    add = out.append
    summaries = []
    add("# ICU 床位调度算法创新与扩大规模验证\n")
    add("## 1. 主要结论\n")
    add("病区变量压缩的研究贡献已经形成可证明的模型等价关系，并通过同条件的 CP-SAT 逐床模型对照得到实际求解证据。在同区同质、没有逐床禁配、在院者必须保留且只计真实换床的主研究设定下，压缩与还原保持非支配目标向量以及每个 ε 子问题的最优值。该结构利用的是 ICU 分区容量，解决床号排列产生的大量同质变量。\n")
    add(f"主实验覆盖 {audit['scenarios']} 个状态、{audit['pairs']} 组两模型配对（{audit['runs']} 条求解记录）。独立 DP/真实床号枚举复验通过。逐床/病区模型状态（最优、不可行、仅可行、未知）分别是 {status_label(audit['statuses']['bed'])}、{status_label(audit['statuses']['zone'])}。所有{audit['paired_optimal']}个双侧证明最优的配对取得相同目标向量，{audit['paired_infeasible']}个双侧证明不可行的配对一致。剩余{audit['unresolved_pairs']}组逐床模型未能完全证明，压缩模型均已证实最优。\n")
    add("## 2. 算法机制及公平比较协议\n")
    add("逐床表示建 $x_{ib}$，每患者至多一床、每床至多一人，移动成本为仍在院患者的原床变化。病区表示建 $y_{ig}=\\sum_{b\\in B_g}x_{ib}$，病区人数不超过该区容量；每患者至多一区，原区不变的患者保留原床，其他患者填补剩余床。任意逐床分配投影后跨区人数不增加，反向还原可以使真实挪床数恰等于跨区人数，因此两种表示在本研究的活跃目标 f1、f4、f5 上具有相同非支配向量。详细约束与证明见 [统一数学模型](../../icu-case-main-work/docs/ICU_RESEARCH_MODEL.md)。\n")
    add("两侧始终固定最大可达占床，使用三项评分整数权重及相同 ε4/ε5 约束，逐层 max f1、min f4、min f5。每阶段调用同版本 CP-SAT，单 worker，种子0，原生 symmetry_level=2，每阶段墙钟预算2秒。一个 ε 子问题最多调用三阶段求解，所以整个子问题允许超过2秒。两侧交替顺序、串行运行、共同预热但不计入结果。每个可行阶段均提取当前解，病区侧还原床号，两边复算六目标和真实床位约束。端到端时间包含建模、求解、提取、复原与验证，不含读取数据、独立前沿计算、写文件和汇总。\n")
    add(f"运行环境为 {main['metadata']['platform']}，{main['metadata']['logical_cpus']} 逻辑CPU，Python {main['metadata']['python']}，OR-Tools {main['metadata']['ortools_version']}。测试过程共享实际电脑负载，报告三次重复中位数及配对范围；不将墙钟结果解释为其他硬件必然达到的速度。\n")
    add("预先用独立精确前沿确定三类 ε4 探针：最紧可行边界、最大收治权重方案的失配、完全放宽边界；去重后每个边界重复3次。动态M=2另外加入完全放宽失配且锁床的边界。完整扫描和探针分别报告。独立参考算法用于核验并选取边界，其时间不计入被测两模型。只有双侧均 OPTIMAL 才统计最优证明加速比；未证实最优的记录照实展示状态与时间。\n")
    add("## 3. 扩大的实验数据与场景\n")
    stats = cohort["stats"]
    add(f"本地缓存扩展出 {stats['expanded_unique_subjects']} 名新增真实主体，其中 ICU模块8位、普通病区52位，与原30人的主体重叠为 {stats['expanded_subject_overlap_with_original']}。合并后有90人。新增60人共有 {stats['expanded_snapshots']} 个三项快照，{stats['expanded_carried_forward_snapshots']} 个沿用历史完整快照，最大年龄 {stats['expanded_max_score_age_hours']} 小时。统一按实际可见血小板、胆红素、肌酐三项评分，重新核对 {stats['lab_evidence_rows_checked']} 次证据记录（跨窗口可重复）。1例普通病区映射使用首个普通病房作为代理；新增 ICU 病例使用首病区映射，完整首/末病区相同但未证实 h24 精确位置。\n")
    add("真实患者来自有完整资料的有限便利样本，新增病例与原案例主体不重叠，但40人三个抽样之间存在重叠。90人使用原30人与新增60人的合并池。120、240人场景仅以新增60人的评分与病区联合分布做带放回的合成压力测试，不能增加真实临床主体数。动态57/30状态由扩展数据的50位初始可见者按评分匹配逐床基线分配，模拟3人离床及10人加入后形成，两个移动预算使用同一状态。\n")
    add(table(["场景", "候选/床", "旧人在床", "挪床上限", "完整扫描", "探针数/重复", "数据来源"], [[LABELS[s['name']], f"{len(s['rows'])}/{len(s['zones'])}", len(s['previous']), s['max_moves'], "是" if s['full_grid'] else "否", f"{len(s['probes'])}/3", s['source']] for s in scenarios]))
    add("\n## 4. 求解效率与可证明性\n")
    rows = []
    for state in scenarios:
        name = state["name"]
        summary = summarize([p for (k, mode, _, _), p in main_pairs.items() if k == name and mode == "probe"])
        summaries.append(dict(name=name, label=LABELS[name], **summary))
        q = summary["both_optimal"]
        rows.append([LABELS[name], f"{summary['bed_vars']}→{summary['zone_vars']}", f"{summary['bed_vars']/summary['zone_vars']:.0f}×",
                     f"{summary['bed_counts'].get('OPTIMAL',0)}/{summary['n']}", f"{summary['zone_counts'].get('OPTIMAL',0)}/{summary['n']}",
                     seconds(summary['bed_medians']['runtime_seconds']), seconds(summary['zone_medians']['runtime_seconds']),
                     f"{q}/{summary['n']}", speed(summary['speedup_median'])])
    add(table(["场景", "指派变量 x→y", "压缩倍数", "逐床证最优", "压缩证最优", "逐床中位秒", "压缩中位秒", "双证最优配对", "双证最优中位加速"], rows))
    add("\n中位耗时列包含达到时限的全部探针；当逐床未证最优时，二者耗时不能直接比较为完成最优任务的加速。最后一列仅使用双侧证明最优的配对，分母为相同的工作目标。变量数不含 CP-SAT 用于常量的辅助变量；完整原始 proto 变量和约束数量也在 JSON 中记录。\n")
    add("![探针耗时与证明比例](compression_efficiency.png)\n")
    all_probe = summarize([p for (_, mode, _, _), p in main_pairs.items() if mode == "probe"])
    add(f"在全部 {all_probe['n']} 对探针中，双侧证最优的 {all_probe['both_optimal']} 对，配对端到端耗时比中位数 {speed(all_probe['speedup_median'])}，范围 {speed(all_probe['speedup_range'][0])}–{speed(all_probe['speedup_range'][1])}；压缩侧更快的配对有 {all_probe['speedup_zone_faster']} 个。探针有重复与样本重叠，该汇总是描述性统计。\n")
    add("### 4.1 耗时构成（全部探针的各阶段中位秒）\n")
    add(table(["场景", "逐床建模", "压缩建模", "逐床求解", "压缩求解", "逐床提取", "压缩提取与复原"], [[s["label"], seconds(s["bed_medians"]["model_build_seconds"]), seconds(s["zone_medians"]["model_build_seconds"]), seconds(s["bed_medians"]["solve_seconds"]), seconds(s["zone_medians"]["solve_seconds"]), seconds(s["bed_medians"]["reconstruction_seconds"]), seconds(s["zone_medians"]["reconstruction_seconds"])] for s in summaries]))
    add("\n### 4.2 完整 ε 网格\n")
    grid_rows = []
    for state in scenarios:
        if not state["full_grid"]:
            continue
        name = state["name"]
        q = summarize([p for (k, mode, _, _), p in main_pairs.items() if k == name and mode == "full_grid"])
        complete = audit["audits"][name]["grid_complete"]
        grid_rows.append([LABELS[name], q["n"], status_label(q["bed_counts"]), status_label(q["zone_counts"]),
                          seconds(q["bed_elapsed"]), seconds(q["zone_elapsed"]), str(complete["bed"]), str(complete["zone"]),
                          speed(q["bed_elapsed"]/q["zone_elapsed"]) if all(complete.values()) else "—"])
    add(table(["场景", "ε格", "逐床 O/I/F/U", "压缩 O/I/F/U", "逐床总秒", "压缩总秒", "逐床完整", "压缩完整", "完整/完整耗时比"], grid_rows))
    add("\nO/I/F/U分别表示 OPTIMAL/INFEASIBLE/FEASIBLE/UNKNOWN。60人40床的逐床扫描在相同预算下不完整，压缩扫描覆盖完整前沿。两边均完整的网格才比较总体耗时比，统计取各格端到端时间之和，未计入独立参考前沿计算。\n")
    add("### 4.3 大规模病区模型的完整扫描（补充运行）\n")
    add(table(["场景", "ε格", "求解最优", "证实不可行", "前沿点数", "全扫描秒"], [[LABELS[s["name"]], len(s["cells"]), s["status_counts"].get("OPTIMAL", 0), s["status_counts"].get("INFEASIBLE", 0), len(s["exact_front"]), seconds(s["summed_runtime_seconds"])] for s in large["scans"]]))
    add("\n上述三组追加运行只测病区模型全扫描，每个整数 ε4 均逐格与独立精确前沿核对。时间包含所有边界的求解与床号复原，排除预热和参考算法；对应逐床模型仅在上一表之外的配对探针中运行，因此不计算完整前沿加速比。\n")
    add("## 5. 进一步控制病区内床号对称性\n")
    add("为防止基线只因同区床号对称而受影响，追加逐床基线的显式排序约束：每区按床号排列，入住患者按固定编号秩递增，空床取末尾哨兵秩。静态情况下同一区内任意合法安排可置换为该形式，保留目标值。该基线额外强化了原生对称处理，但仍保留患者×床位变量。排序约束只用于无旧床的静态对照，动态原床成本会破坏置换对称，不能直接移植。两侧均保持原生 symmetry_level=2，补充测试单独串行配对。\n")
    ordered_summary = []
    for state in ordered["scenarios"]:
        n = state["name"]
        q = summarize([p for (k, _, _, _), p in ordered_pairs.items() if k == n])
        ordered_summary.append([LABELS[n], q["n"], q["bed_vars"], q["zone_vars"], status_label(q["bed_counts"]), status_label(q["zone_counts"]),
                                seconds(q["bed_medians"]["runtime_seconds"]), seconds(q["zone_medians"]["runtime_seconds"]), speed(q["speedup_median"])])
    add(table(["场景", "对数", "逐床变量", "病区变量", "排序逐床 O/I/F/U", "压缩 O/I/F/U", "逐床中位秒", "压缩中位秒", "双最优中位加速"], ordered_summary))
    add(f"\n补充试验 {ordered_audit['runs']} 条记录通过独立复验。在30/20小例中显式排序逐床模型仍能证明最优，但病区压缩继续具有速度优势。60/40和90/45的排序模型在该阶段预算下仍有未证最优的格子。这说明效果不仅来自与未经整理的逐床基线比较，且该结论依赖所试编码、场景和预算。\n")
    add("## 6. 解质量及规模扩大后的前沿\n")
    add(table(["场景", "独立参考前沿点数", "(Σw, 失配, 挪床) 完整目标向量", "压缩探针是否全部证最优"], [[LABELS[s["name"]], len(s["oracle_front"]), front_text(s["oracle_front"]), "是" if q["zone_counts"].get("OPTIMAL", 0) == q["n"] else "否"] for s, q in zip(scenarios, summaries)]))
    add("\n完整参考前沿由独立算法得到；主实验完整扫描的三组场景同时对照两套 CP-SAT 实现，另外90/45、120/60、240/120完成了压缩侧完整扫描，其余场景仅运行代表 ε 探针。动态57/30的两个移动预算显示已有患者保护后仍可通过有限换床形成不同权重与匹配组合。压缩保持这些目标值，改善的是求解过程和证明能力；同约束下的精确逐床模型与压缩模型理论最优结果相同。\n")
    add("### 6.1 逐边界核查数据\n")
    probe_rows = []
    for state in scenarios:
        for e in state["probes"]:
            pairs = [p for (name, mode, epsilon, _), p in main_pairs.items() if name == state["name"] and mode == "probe" and epsilon == tuple(e)]
            q = summarize(pairs)
            target = min((v for v in state["oracle_front"] if v[1] <= e[0] and v[2] <= e[1]), key=lambda v: (-v[0], v[1], v[2]))
            incumbent = [p["bed"]["f"] for p in pairs if "f" in p["bed"]]
            bed_values = "、".join(sorted({f"({v[1]/1000:.1f},{v[4]},{v[5]})" for v in incumbent})) or "无可行记录"
            probe_rows.append([LABELS[state["name"]], str(tuple(e)), front_text([target]), status_label(q["bed_counts"]), status_label(q["zone_counts"]), bed_values, seconds(q["bed_medians"]["runtime_seconds"]), seconds(q["zone_medians"]["runtime_seconds"]), speed(q["speedup_median"])])
    add(table(["场景", "ε4/ε5", "真最优目标", "逐床 O/I/F/U", "压缩 O/I/F/U", "逐床取得的可行目标", "逐床秒", "压缩秒", "双最优加速"], probe_rows))
    add("\n完整结果 JSON 保留每个已取得的具体床位、等待名单、目标值、每层求解状态及界。对于 FEASIBLE，保留当时的可行解并通过独立目标上界/下界检查；UNKNOWN 不能判断不可行或最优。\n")
    add("## 7. 论文中可以主张的算法贡献\n")
    add("1. 在明确的同区无逐床禁配模型成立条件下，给出从逐床变量到病区变量的投影和保持原床的精确复原构造，建立非支配目标向量保持的证明。变量规模由 $N B$ 降为 $N G$，其中 G 为病区数，实测5个病区，压缩倍数 B/5。\n2. 在同目标、同 ε 边界、同停止条件下，利用独立前沿验证两个编码的数学正确性，并量化变量压缩、计时和限时证明能力。该优势在90位真实病例条件以及120/240合成规模压力下都得到了对应证据。\n3. 将同区不挪床的复原规则与多目标滚动结合，在第8、12小时及扩大后的57人动态状态中检验有限挪床的具体取舍，验证留院者持续占床、一床一人及实际挪床数满足预算。\n")
    add("上述贡献属于该类 ICU 床位分配的结构压缩与求解实现优化。CP-SAT、ε约束和病区资源聚合均为已有方法或思想，不能未经更广泛文献核查宣称通用算法首创。当前试验支持计算效率与当前目标的最优证明能力，不能说临床死亡率、真实等待时间或医院管理质量已改善。未来如果启用逐床设备、硬隔离禁配、护理匹配或不可用旧床，同区同质假设须再验证；目前结果不覆盖这些情况。现有研究的可复现规模仍受原始缓存的完整病例框限制。\n")
    add("## 8. 证据与重建\n")
    add("主结果 `benchmark_results.json`、复验 `benchmark_validation.json`；补充结果 `ordered_baseline_results.json`、复验 `ordered_baseline_validation.json`；大规模压缩完整扫描 `large_fronts.json`；新增匿名数据 `expanded_cohort.json`，提取 `prepare_expanded_cohort.py`。主实验输入文件和输出哈希均已核验。\n")
    add(table(["证据", "SHA-256"], [[k, v] for k, v in main["metadata"]["source_sha256"].items()] + [["主实验", audit["results_sha256"]], ["排序基线补充", ordered_audit["results_sha256"]]]))
    return "\n\n".join(out) + "\n", summaries


def plot_efficiency(summaries, output):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    plt.rcParams["font.family"] = "Microsoft YaHei"
    plt.rcParams["axes.unicode_minus"] = False
    labels = [s["label"] for s in summaries]
    y = np.arange(len(labels))
    fig, (lhs, rhs) = plt.subplots(1, 2, figsize=(14, 8.3), gridspec_kw={"width_ratios":[1.55, 1]}, sharey=True)
    colors = ("#B46A35", "#137E83")
    for i, form in enumerate(("bed", "zone")):
        pos = y + (i - 0.5) * .29
        times = [s[f"{form}_medians"]["runtime_seconds"] for s in summaries]
        rates = [s[f"{form}_counts"].get("OPTIMAL", 0) / s["n"] * 100 for s in summaries]
        label = "逐床变量" if i == 0 else "病区变量"
        lhs.barh(pos, times, height=.27, color=colors[i], label=label)
        rhs.barh(pos, rates, height=.27, color=colors[i])
        for k, (rate, t) in enumerate(zip(rates, times)):
            lhs.text(t * 1.06, pos[k], f"{t:.3f}", va="center", fontsize=8)
            rhs.text(rate + 1.5, pos[k], f"{rate:.0f}%", va="center", fontsize=8)
    lhs.set_yticks(y, labels, fontsize=10)
    lhs.invert_yaxis()
    lhs.set_xscale("log")
    lhs.set_xlim(.004, 6)
    rhs.set_xlim(0, 120)
    rhs.set_xticks([0, 25, 50, 75, 100])
    lhs.set_xlabel("端到端中位时间（秒，对数刻度）")
    rhs.set_xlabel("证明最优的比例（%）")
    lhs.set_title("全部探针耗时", loc="left", fontsize=14, fontweight="bold")
    rhs.set_title("在相同阶段预算下证明最优", loc="left", fontsize=14, fontweight="bold")
    for ax in (lhs, rhs):
        ax.grid(axis="x", alpha=.2)
        ax.set_axisbelow(True)
        ax.spines[["top", "right"]].set_visible(False)
    fig.suptitle("病区压缩与逐床 CP-SAT 的配对实测", x=.14, ha="left", fontsize=19, fontweight="bold")
    fig.legend(*lhs.get_legend_handles_labels(), loc="upper right", bbox_to_anchor=(.96,.95), frameon=False, ncol=2)
    fig.text(.14, .035, "每个预定 ε 探针重复3次。每阶段2秒预算；未证最优的耗时包含截断，不能作为完整最优任务加速比。", fontsize=10, color="#485560")
    fig.subplots_adjust(left=.14, right=.96, bottom=.11, top=.86, wspace=.15)
    fig.savefig(output, dpi=220, bbox_inches="tight", facecolor="white")
    fig.savefig(output.with_suffix(".svg"), bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--plot", action="store_true")
    args = parser.parse_args()
    path = args.directory
    main_data, audit = read_verified(path / "benchmark_results.json", path / "benchmark_validation.json")
    ordered, ordered_audit = read_verified(path / "ordered_baseline_results.json", path / "ordered_baseline_validation.json")
    cohort = json.loads((path / "expanded_cohort.json").read_text(encoding="utf-8"))
    large = json.loads((path / "large_fronts.json").read_text(encoding="utf-8"))
    if large["source_sha256"] != audit["results_sha256"] or not large["independent_cell_check"]:
        raise ValueError("Large scans did not use the audited benchmark inputs")
    report, summary = render(main_data, audit, ordered, ordered_audit, cohort, large)
    (path / "ICU算法压缩效率与规模验证报告.md").write_text(report, encoding="utf-8")
    (path / "benchmark_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.plot:
        plot_efficiency(summary, path / "compression_efficiency.png")
    print(f"Wrote benchmark report: {path}")


if __name__ == "__main__":
    main()
