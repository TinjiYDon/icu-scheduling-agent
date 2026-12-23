"""Write a local, reproducible report from the audited research artifacts."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


LABELS = {
    "random_bed_reference": "评分前20名随机分床",
    "fcfs_matching": "先到先得＋匹配",
    "sofa_greedy": "评分贪心逐床",
    "sofa_matching": "评分排序＋全局匹配",
    "weighted": "固定加权CP-SAT",
    "current_score_greedy": "当前评分贪心",
    "current_score_matching": "当前评分＋全局匹配",
    "frozen_score_greedy": "冻结评分贪心",
    "pareto": "当前评分Pareto CP-SAT",
    "frozen_score_pareto": "冻结评分Pareto CP-SAT",
}


def table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        assert len(row) == len(headers)
        lines.append("| " + " | ".join(str(x).replace("|", "\\|") for x in row) + " |")
    return "\n".join(lines)


def selected(answer):
    return answer.get("selected", answer)


def fcols(solution):
    a, w, severe, balance, mismatch, moves = solution["f"]
    return [a, f"{w/1000:.1f}", severe, balance, mismatch, moves, len(solution["waiting"])]


def vector(solution):
    f = solution["f"]
    return f"({f[1]/1000:.1f}, {f[4]}, {f[5]})"


def admissions(solution, previous, names):
    return "、".join(f"{p}→{names[str(b)]}" for p, b in sorted(solution["assignment"].items()) if p not in previous) or "无"


def moves(solution, previous, names):
    return "、".join(f"{p} {names[str(b)]}→{names[str(solution['assignment'][p])]}"
                    for p, b in sorted(previous.items()) if solution["assignment"][p] != b) or "无"


def compact(values):
    return "、".join(values) or "无"


def bed_table(solutions, zones, names, rows):
    patients = {r["pid"]: r for r in rows}
    maps = [{str(b): p for p, b in answer["assignment"].items()} for _, answer in solutions]
    data = []
    for b in sorted(zones, key=lambda k: names[k]):
        values = [names[b], zones[b]]
        for occupants in maps:
            p = occupants.get(b)
            if p is None:
                values.append("空")
            else:
                row = patients[p]
                values.append(f"{p}({row['score']})" + ("*" if row["zone"] != zones[b] else ""))
        data.append(values)
    return table(["床号", "分区"] + [label for label, _ in solutions], data)


def render(result, audit):
    zones, names = result["bed_zones"], result["bed_names"]
    static = result["static"]
    front = sorted(static["methods"]["pareto"]["front"], key=lambda x: (x["f"][4], -x["f"][1]))
    methods = [(LABELS[k], selected(v), v) for k, v in static["methods"].items() if k != "pareto"]
    methods.extend((f"Pareto S{i}", s, s) for i, s in enumerate(front, 1))
    fixed = result["fixed_rolling"]
    sensitivity = result["move_sensitivity"]
    rolling = result["unified_rolling"]
    sizes = result["size_sensitivity"]
    out = []
    add = out.append
    add("# ICU 床位调度：统一模型、算法与补充对比实验\n")
    add("## 1. 已完成的研究工作\n")
    add("基于原30位患者、20张设计床位案例，统一采用同一 ICU-only CP-SAT 模型、0–12三项评分、最大可达占床、病区失配人数和旧患者挪床人数。已实际运行静态方法与完整整数 ε 前沿、七个固定决策状态的策略对比及冻结/更新评分消融、三个释放床位时点的 M=0/1/2 实验、七轮独立执行轨迹，以及容量和样本子集敏感性检查。所有结果由同一程序生成，逐床复算与独立前沿验证记录见 `research_validation.json`。\n")
    counts = audit["statuses_excluding_reused_M0"]
    add(f"独立复验通过。去除重复引用的 M=0 后，实际核查 {audit['scans_excluding_reused_M0']} 次完整扫描、{audit['cells_excluding_reused_M0']} 个 ε 格子，其中 {counts['OPTIMAL']} 个证实最优、{counts['INFEASIBLE']} 个证实不可行。含重复引用时为 {audit['scans']} 份扫描、{audit['cells']} 格。这些是求解批次而非独立患者样本数。\n")
    add("## 2. 模型口径与实验设定\n")
    add("论文采用患者×病区二元变量求解，病区容量约束、一人至多一个去向、在床患者保留、挪床上限。各区内部床可互换且无逐床禁配，先保留仍在原区患者的原床，再填充各区剩余床号。30名患者20床时，整数分配变量由600个患者×床变量缩为150个患者×病区变量。该构造保持当前模型所有非支配目标向量及每个 ε 子问题最优值。数学公式、等价性证明与伪代码见 [统一研究模型](../../icu-case-main-work/docs/ICU_RESEARCH_MODEL.md)。\n")
    add(table(["要素", "实际采用的设定"], [
        ["30位患者", "20位ICU模块来源（含中间监护）＋10位本次住院仅普通病区，均模拟申请ICU"],
        ["评分", "凝血/肝/肾三项0–12分；W=1000+100s，展示w=W/1000；无额外入队门槛"],
        ["20张床", "ISO、MICU、SICU、CCU、NICU各4；ISO设施编号仍参与失配计算"],
        ["约束", "每人至多一床、每床至多一人、留院保护、最大可达占床、挪床预算；普通病房容量为0，呼吸机不纳入，隔离需求约束关闭"],
        ["目标", "f0床位人数固定可达上限；f1收治整数权重最大；f2恒0；f3负荷极差诊断；f4失配最小；f5旧人挪床最小"],
        ["ε枚举", "ε4=0至床位总数，ε5=0至min(M,旧人)；逐层max f1,min f4,min f5；按活跃三轴去重支配"],
        ["选点", "先最大f1，再最小f4，再最小f5"],
        ["固定加权", "max(f1−100f4−100f5)，并列同词典序"],
        ["时间", "2小时一步；按个体24–36小时的可见评分快照，缺测沿用历史完整快照"],
    ]))
    add("\nMIMIC患者来源、真实病区、性别/年龄、实验室数据和旧案例实际病区去向见 [原30人完整备查材料](../icu_case_30_20_20261112/ICU调度案例_30人20床.md)（含原始标识，仅限本地核查）。去标识化日期跨患者不可直接作同一日历队列；临床历史不含完整模拟申请与资源状态，真实医生决策不能按20床反事实条件复原。\n")
    add("### 静态模型的30位患者输入（匿名）\n")
    add(table(["患者", "来源组", "首选病区", "三项评分", "显示权重", "整数W"], [[r["pid"], "ICU模块" if int(r["pid"][1:]) <= 20 else "普通病区", r["zone"], r["score"], f"{r['W']/1000:.1f}", r["W"]] for r in static["rows"]]))
    add("## 3. 静态算法对比：谁入住、床位安排和 Pareto 取舍\n")
    add(table(["方案", "f0", "Σw↑", "f2", "f3", "f4↓", "f5↓", "等待", "状态", "秒"], [[n, *fcols(s), s["status"], f"{s['runtime_seconds']:.4f}"] for n, s, _ in methods]))
    add(f"\n完整前沿为 {compact([vector(s) for s in front])}（权重和、失配、挪床）。全扫用时 {static['methods']['pareto']['runtime_seconds']:.3f}s，状态统计 {static['methods']['pareto']['grid_status_counts']}。上表各前沿代表的耗时只计取得该代表的 ε 子问题，不等于生成整个前沿的用时。\n")
    add("静态FCFS的30位患者同一模拟时刻到达，并列按P编号，因此只是确定性的比较规则。评分贪心、全局匹配和固定加权CP-SAT在本样本与高权重前沿点打平。ε方法给管理者显示权重与匹配的取舍，并不会使每个单目标都优于贪心。随机分床采用固定种子43，只是无匹配规则的单次参照。\n")
    add("### 逐床对比（星号表示失配，括号内为当前三项分数）\n")
    add(bed_table([(n, s) for n, s, _ in methods], zones, names, static["rows"]))
    add("\n" + table(["方案", "等待名单"], [[n, compact(s["waiting"])] for n, s, _ in methods]))
    add("\n两个代表方案的收治集合差异如下（同目标的具体床号并非唯一）。\n")
    p1, p2 = set(front[0]["assignment"]), set(front[-1]["assignment"])
    add(f"S1 独有收治 {compact(sorted(p1-p2))}，S2 独有收治 {compact(sorted(p2-p1))}。前沿完全相同的目标向量可能有多种患者并列选择与床号排列。本次使用统一求解器输出的具体代表。\n")
    add("## 4. 动态固定状态对照与评分更新作用\n")
    add("固定使用旧案例7个决策前状态，在每个状态下让所有方法共用候选池、原床和可用资源，旧人锁床。冻结分取患者首次在模拟队列可见时的分数。各方法统一按当期分数评价；冻结分的 OPTIMAL 与前沿仅对冻结分决策目标成立，当期复算值可能被更新分方案支配。表格的新增服务权重只计新进入 ICU 的患者，以便剔除既有患者评分变化造成的存量差异。以下条件快照比较不计算跨策略累计等待。\n")
    entries = []
    for state in fixed:
        for key, answer in state["methods"].items():
            sol = selected(answer)
            new = set(sol["assignment"]) - set(state["previous"])
            new_w = sum(r["W"] for r in state["rows"] if r["pid"] in new)
            entries.append([state["hour"], LABELS[key], *fcols(sol), f"{new_w/1000:.1f}", admissions(sol, state["previous"], names), sol["status"]])
    add(table(["时点h", "方法", "f0", "Σw↑", "f2", "f3", "f4↓", "f5↓", "等待", "新增Σw", "新增入床", "状态"], entries))
    add("\n### 重点解释第8小时\n")
    t8 = next(s for s in fixed if s["hour"] == 8)
    update = selected(t8["methods"]["pareto"])
    frozen = selected(t8["methods"]["frozen_score_pareto"])
    base = {r["pid"]: r for r in t8["frozen_rows"]}
    add(table(["等待患者", "偏好病区", "冻结评分", "当前评分", "当前分方案", "冻结分方案"], [[r["pid"], r["zone"], base[r["pid"]]["score"], r["score"], names[str(update["assignment"][r["pid"]])] if r["pid"] in update["assignment"] else "等待", names[str(frozen["assignment"][r["pid"]])] if r["pid"] in frozen["assignment"] else "等待"] for r in t8["rows"] if r["pid"] not in t8["previous"]]))
    add(f"\n更新分与冻结分分别得到 {vector(update)} 和 {vector(frozen)}（均按当前分评价）。P19 首次可见时为0分，当前2分。冻结分让P19继续等候，更新分让其参与本轮收治，选择变化可以用当前评分直接解释。其它时点若无空床，即使更新病情也不会改变原床；多个方法在六个时点的当前权重结果一致。本例展示具体增量，不将其解释成总体策略显著优越。\n")
    add("## 5. 有限挪床敏感性：稳定性与病区匹配\n")
    add("各时点使用同一预决策状态，分别允许最多0、1、2次挪床，选点规则保持一致。表中为实际达到的最高服务权重方案，在相同权重中尽量减少失配并控制移动。\n")
    move_rows = []
    for state in sensitivity:
        for budget, answer in state["comparisons"].items():
            sol = selected(answer)
            move_rows.append([state["hour"], budget, f"{sol['f'][1]/1000:.1f}", sol["f"][4], sol["f"][5], moves(sol, state["previous"], names), admissions(sol, state["previous"], names), len(answer["front"]), compact([vector(s) for s in answer["front"]])])
    add(table(["时点h", "上限M", "Σw↑", "失配", "实挪床", "在床移动", "新补入", "前沿点数", "完整三轴前沿"], move_rows))
    add("\n第4小时允许换床也未提升选定方案；第8小时高权重方案以一次移动减少一人失配；第12小时权重保持24.9，失配依次为9、8、7，实际挪床为0、1、2。存在无收益时不移动的情况，表明移动预算适用于明确的取舍分析。\n")
    add("## 6. 实际执行统一模型的连续七轮调度\n")
    add("这一轨迹重新执行当前模型选中的方案，下一轮继承其真实床位。初始26位可见，另4人在2/6小时到达；4/8/12小时由固定种子1942从当时在床者抽2人模拟离床。与之前展示案例的并列患者代表不同，因此模拟离床身份可能不同。不得把这条轨迹与固定快照的差值解释为策略效果。\n")
    add(table(["时点h", "到达", "模拟离床", "在床", "等待", "未到达", "累计离床", "Σw", "失配", "挪床", "新补入"], [[s["hour"], compact(s["arrivals"]), compact(s["simulated_departures"]), len(s["occupied"]), len(s["waiting"]), len(s["pending"]), len(s["discharged_total"]), f"{s['executed']['f'][1]/1000:.1f}", s["executed"]["f"][4], s["executed"]["f"][5], admissions(s["executed"], s["previous"], names)] for s in rolling]))
    add("\n" + table(["床号", "分区"] + [f"T+{s['hour']}h" for s in rolling], [[names[b], zones[b], *[next((p for p, bed in s["occupied"].items() if str(bed) == b), "空") for s in rolling]] for b in sorted(zones, key=names.get)]))
    add("\n" + table(["时点h", "完整等待名单"], [[s["hour"], compact(s["waiting"])] for s in rolling]))
    add("\n## 7. 资源与样本压力敏感性\n")
    add("30人固定全集分别配置15、20、25张床，5个病区等分为3、4、5张。另用随机种子42–46从同一30人池各取20人，保持20床。子样本可能重叠，因此这些结果属于该组病例内部的敏感性检查。40人以上独立样本未扩抽，不能进行总体外推。\n")
    add(table(["场景", "人数/床", "贪心(Σw,f4,f5)", "全局匹配", "加权CP", "Pareto执行", "完整前沿", "扫描秒"], [[s["name"], f"{len(s['rows'])}/{len(s['bed_zones'])}", vector(s["methods"]["current_score_greedy"]), vector(s["methods"]["current_score_matching"]), vector(s["methods"]["weighted"]), vector(selected(s["methods"]["pareto"])), compact([vector(v) for v in s["methods"]["pareto"]["front"]]), f"{s['methods']['pareto']['runtime_seconds']:.3f}"] for s in sizes]))
    add("\n床位较少时出现更多收治优先权与失配的组合；25床点在该样本仅有一个非支配向量。20人/20床样本中人人可入住，服务权重固定，前沿自然退化。不同床数下的绝对失配人数不可直接当作匹配率，建议同时报告 f4/f0。\n")
    add("## 8. 附表：全部固定状态和挪床方案的具体床位\n")
    add("每格为病例编号(当前评分)，*标记失配。后续时点使用同一原床状态输入，不应把各列首尾串联为一条策略轨迹。完整逐方案求解阶段及个体评分快照在 `research_results.json`。\n")
    for state in fixed:
        sols = [(LABELS[k], selected(v)) for k, v in state["methods"].items()]
        add(f"### T+{state['hour']}h，固定状态\n")
        add(bed_table(sols, zones, names, state["rows"]))
        add("\n" + table(["方法", "等待名单"], [[name, compact(sol["waiting"])] for name, sol in sols]))
    for state in sensitivity:
        sols = [(f"M={budget}", selected(v)) for budget, v in state["comparisons"].items()]
        add(f"\n### T+{state['hour']}h，稳定性方案\n")
        add(bed_table(sols, zones, names, state["rows"]))
        add("\n" + table(["方案", "等待名单"], [[name, compact(sol["waiting"])] for name, sol in sols]))
        complete = state["comparisons"]["2"]["front"]
        if len(complete) > 1:
            add(f"\n**M=2 条件下的全部非支配代表解（Σw, f4, f5）**\n")
            all_solutions = [(vector(s), s) for s in complete]
            add(bed_table(all_solutions, zones, names, state["rows"]))
            add("\n" + table(["目标向量", "实际旧床移动", "候选补入", "等待名单"], [[n, moves(s, state["previous"], names), admissions(s, state["previous"], names), compact(s["waiting"])] for n, s in all_solutions]))
    add("\n### 资源敏感性逐床表\n")
    for state in sizes:
        sols = [(LABELS[k], selected(v)) for k, v in state["methods"].items() if k != 'pareto']
        sols.extend((f"Pareto S{i}", s) for i, s in enumerate(sorted(state['methods']['pareto']['front'], key=lambda x: (x['f'][4], -x['f'][1])), 1))
        add(f"\n#### {state['name']}\n")
        add(bed_table(sols, state["bed_zones"], state["bed_names"], state["rows"]))
        add("\n" + table(["方法/方案", "等待名单"], [[name, compact(sol["waiting"])] for name, sol in sols]))
    add("\n## 9. 如何回应老师的五个核心问题\n")
    add(table(["问题", "可以使用的证据"], [
        ["CP-SAT如何建模", "统一研究模型公式、区变量等价性和逐床复原，再展示静态表"],
        ["难在哪里", "静态权重26.2/26.3与失配6/7的冲突；T+8有限挪床前沿；同区床号对称性"],
        ["为什么动态", "首次26人，第二轮来2人但无空床，腾床后才补位；T+8固定状态评分消融；七轮实际提交选点"],
        ["有什么创新", "可说明的占床约束下多目标分配、同质区压缩与床号复原的等价性、有限挪床滚动取舍；这些是应用建模及实现贡献，不能直接称通用求解算法首创"],
        ["对比试验是否有效", "同输入同约束、逐床方案及完整前沿验证；贪心打平、T+4允许挪床仍无收益等结果照实报告"],
    ]))
    add("\n对策建议可以围绕三个现象展开：显式设置可接受的失配范围，维护可见评分和等床队列，结合临床审批使用有限挪床上限。请把文献机制比较沿用已制定的 [老师意见与详细解决方案](../ICU床位调度研究_老师意见与详细解决方案.md)。全年异口径实验仍属已有历史探索，正文优先采用本次统一口径结果。\n")
    add("## 10. 可复现与验证\n")
    add("从工作区根目录执行如下命令（已有本地输入，无需重新扫描 MIMIC 全表）。\n")
    add("```powershell\n& .\\.venv\\Scripts\\python.exe -B icu-case-main-work/scripts/case_study/run_research_comparisons.py --input output/icu_case_30_20_20261112/case_30_20_results.json --output output/icu_research_comparisons/research_results.json\n& .\\.venv\\Scripts\\python.exe -B icu-case-main-work/scripts/case_study/verify_research_comparisons.py output/icu_research_comparisons/research_results.json --case output/icu_case_30_20_20261112/case_30_20_results.json --out output/icu_research_comparisons/research_validation.json\n& .\\.venv\\Scripts\\python.exe -B icu-case-main-work/scripts/case_study/write_research_report.py output/icu_research_comparisons/research_results.json output/icu_research_comparisons/research_validation.json --out output/icu_research_comparisons/ICU统一模型与对比实验报告.md\n```\n")
    add(table(["证据哈希", "SHA-256"], [[k, v] for k, v in result["metadata"]["source_sha256"].items()] + [["实验参数", result["metadata"]["parameters_sha256"]], ["最终结果", audit["results_sha256"]]]))
    return "\n\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("validation", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    raw = args.results.read_bytes()
    audit = json.loads(args.validation.read_text(encoding="utf-8"))
    if audit["status"] != "passed" or audit["results_sha256"] != hashlib.sha256(raw).hexdigest():
        raise ValueError("Requires a passing verification of this exact results file")
    markdown = render(json.loads(raw), audit)
    args.out.write_text(markdown, encoding="utf-8")
    print(f"Wrote {args.out} ({len(markdown)} characters)")


if __name__ == "__main__":
    main()
