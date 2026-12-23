"""Create the final confirmation and exact-solver report from saved experiments."""
from __future__ import annotations

from statistics import mean

from run_pressure_confirmation import OUT, PRIMARY, METHODS, SPECS, load, save
from write_stability_report import label, table, metrics_table, paired_table, literature_table


def effect(m,b):
    return (f"匹配率 {b['matching_rate']:.2%}→{m['matching_rate']:.2%}（{100*(m['matching_rate']-b['matching_rate']):+.3f}个百分点），"
            f"换床率 {b['moves_per_100_patient_days']:.3f}→{m['moves_per_100_patient_days']:.3f}（变化 {m['moves_per_100_patient_days']/b['moves_per_100_patient_days']-1:+.2%}），"
            f"高优先平均等待 {b['high_mean_wait_h']:.3f}→{m['high_mean_wait_h']:.3f}h，病情加权等待 {b['weighted_wait_h_per_applicant']:.3f}→{m['weighted_wait_h_per_applicant']:.3f}h。")


def load_table(stage):
    rows = [["负荷","原→门控匹配率","原→门控换床率","原→门控高优先等待h","固定1%→门控匹配率","固定1%→门控换床率"]]
    for level,entry in stage["by_load"].items():
        m = entry["summary"]
        old,new,fixed = m["current"],m[PRIMARY],m["budget_010"]
        rows.append([level,f"{old['matching_rate']:.2%}→{new['matching_rate']:.2%}",
                     f"{old['moves_per_100_patient_days']:.3f}→{new['moves_per_100_patient_days']:.3f}",
                     f"{old['high_mean_wait_h']:.3f}→{new['high_mean_wait_h']:.3f}",
                     f"{fixed['matching_rate']:.2%}→{new['matching_rate']:.2%}",
                     f"{fixed['moves_per_100_patient_days']:.3f}→{new['moves_per_100_patient_days']:.3f}"])
    return table(rows)


def size_load_table(stage):
    rows = [["规模和负荷","申请者/场","实际需求床时比（均值/范围）","原→门控匹配率","原→门控换床率"]]
    for key,x in stage["by_size_load"].items():
        a,b = x["summary"]["current"],x["summary"][PRIMARY]
        rows.append([key,f"{x['application_count']:.0f}",f"{x['offered_mean']:.2f} [{x['offered_range'][0]:.2f},{x['offered_range'][1]:.2f}]",
                     f"{a['matching_rate']:.2%}→{b['matching_rate']:.2%}",f"{a['moves_per_100_patient_days']:.3f}→{b['moves_per_100_patient_days']:.3f}"])
    return table(rows)


def criterion_table(acceptance):
    names = {"matching_noninferiority":"匹配率差单侧95%下界≥−1pp", "admission_noninferiority":"入床率差单侧95%下界≥−1pp",
             "high_wait_noninferiority":"高优先等待差上界≤+0.25h", "weighted_wait_noninferiority":"加权等待差上界≤+0.10h",
             "move_rate_reduction":"换床率点估计下降≥20%且比值单侧95%上界<1", "priority_and_feasibility":"严格优先权、零回退及可行性"}
    return table([["预先冻结门槛","结果"],*[[names[k],"通过" if value else "未通过"] for k,value in acceptance.items()]])


def diff_table(stats,comparison="队列门控−固定1%"):
    rows = [[f"指标（{comparison}）","配对平均差","双侧95%区间"]]
    for key,label_,scale in (("matching_rate","匹配率（百分点）",100),("moves_per_100_patient_days","换床率",1),
                             ("high_mean_wait_h","高优先等待（h）",1),("weighted_wait_h_per_applicant","加权等待（h）",1),
                             ("admission_rate","入床率（百分点）",100)):
        v = stats[key]
        rows.append([label_,f"{v['difference']*scale:+.3f}",f"[{v['ci95'][0]*scale:+.3f},{v['ci95'][1]*scale:+.3f}]"])
    return table(rows)


def timing_table(data):
    rows = [["床数","状态数","原CP-SAT中位ms","精确分组中位ms","配对中位加速倍数","分组较慢状态数","病人类中位数"]]
    for beds,m in data["summary"].items():
        rows.append([beds,m["states"],f"{m['original_median_ms']:.3f}",f"{m['grouped_median_ms']:.3f}",
                     f"{m['median_paired_speedup']:.2f}",m["slower_grouped_states"],f"{m['median_classes']:.1f}"])
    return table(rows)


def main():
    protocol = load(OUT/"protocol.json")
    v = load(OUT/"validation.json")
    stats = load(OUT/"statistics.json")
    fresh = load(OUT/"clinical_cohort.json")
    replay,timing,rolling = [load(OUT/f"exact_{s}.json") for s in ("replay","timing","rolling")]
    binding = load(OUT/"exact_binding_timing.json")
    interval = load(OUT/"interval_sensitivity.json")
    main_result,sensitivity = stats["confirmation"],stats["capacity_sensitivity"]
    main = main_result["summary"]
    total = sum(s["decisions"] for s in v["stages"].values())
    total_runs = sum(s["trajectories"] for s in v["stages"].values())
    primary = main_result["statistics"]
    surge = main_result["by_load"]["surge"]
    surge_stats = surge["statistics"]["comparisons_to_current"][PRIMARY]
    sensitivity_surge = sensitivity["by_load"]["surge"]
    all_pass = primary["all_criteria_passed"]
    gate_vs_fixed = surge["queue_vs_fixed"]
    raw_moves = {m:main[m]["moves"]*main[m]["n"] for m in ("current",PRIMARY)}
    rolling_m = rolling["summary"]["pressure_queue_exact"]
    rec = [replay[k] for k in ("confirmation","capacity_sensitivity")]
    exact_states = sum(r["states"] for r in rec)
    identical = sum(r["identical_assignments"] for r in rec)

    parts = ["# ICU 压力自适应模型独立确认与精确分组算法研究",
             "## 1. 主要结论",
             f"冻结的排队压力门控模型，首次使用与旧候选完全不重叠的 {len(fresh['profiles'])} 位 ICU 患者属性池进行正式确认。{effect(main[PRIMARY],main['current'])} 正式总体六项验收门槛{'全部通过' if all_pass else '未全部通过'}。",
             f"此前探索的门控模型保持所有原参数，文献方法也沿用此前开发集参数。主实验 {v['stages']['confirmation']['scenarios']} 个配对场景，额外容量敏感性 {v['stages']['capacity_sensitivity']['scenarios']} 个，正式验证共 {total_runs} 条轨迹、{total} 次调度决策。",
             f"最新模型的第三项预测成本现已纳入等价分组求解。两种门控在同状态 {exact_states} 次精确重放中全部目标与审计字段一致。具体分配一致 {identical} 次，其他等价解可能产生不同后续余量和离院时刻。",
             "## 2. 冻结方法和确认协议",
             "主方法为出现排队时收紧额外匹配预算的方案。当前可见等待与在院患者总数超过床数时，本轮额外失配为0。其他时点保留累计局部失配1%及向上取整的2.5%瞬时人数上限。严格最大收治优先权、最大可达占床及有限换床约束不变。",
             r"记当状态最少失配 $D^*$、锁旧床最少失配 $D^0$、在院换床数 $R$、剩余时间与压力加权失配 $H$。新模型在预算约束 $D\le\min(D^0,D^*+a)$ 内词典序最小化 $(R,D,H)$。压力门控仅根据当前可见状态决定 $a$，累计额外失配比例仍不超过1%。",
             "原始源数据的候选排名为2501–5500。前2500名旧候选完整及不完整病例全部排除，并从源数据重构过去1068名完整病例以检验无患者重叠。新池 h24 三项 SOFA 完整，7个评分快照及历史剩余ICU时长，后续评分可能携带最近值。预测器、偏好需求比例和原论文适配费用均冻结于旧356名开发病例。",
             "各场模拟五天，每两小时调度，40/80床、初始占床50%、每期最多4/8人换床。四个目标新申请需求床时比为0.75、1.05、1.40、2.40。每场无患者重用，跨场共享同一新属性池。五病区同质床位，ISO按通用容量计算，无个体设备/隔离禁配。",
             "主实验12个事件种子区组，每组包含两种规模和四档负荷。容量敏感性使用8个额外种子，80床按开发需求比例配置。配对区间按种子区组自助重采样10000次，反映固定新病例池上的事件不确定性。高优先组为初始三项评分≥4的研究分层，期末未收治患者等待截尾。",
             "文献对照保持之前复现范围，O’Reilly 的固定规则、Vancroonenburg 的反应式预计失配时长+移动费用模型（原映射132和旧开发校准36），以及 Wan 启发式同域 NSGA-II（50个体、25代）。论文原文：[O’Reilly 2025](https://link.springer.com/article/10.1007/s10479-025-06553-4)、[Vancroonenburg 2016](https://link.springer.com/article/10.1007/s10479-013-1478-1)、[Wan 2023](https://www.nature.com/articles/s41598-023-45777-x)。完整原论文复现范围见[前轮报告](../icu_literature_benchmark/ICU文献复现与小规模量化对比报告.md)。",
             "## 3. 新患者池正式量化比较",
             metrics_table(main),
             table([["方法","平均重复换床/场","平均当前评分≥4换床/场","总回退次数","总优先权损失期数"],
                    *[[label(n),f"{main[n]['repeat_moves']:.3f}",f"{main[n]['high_score_moves']:.3f}",v['stages']['confirmation']['by_method'][n]['fallbacks'],v['stages']['confirmation']['by_method'][n]['priority_loss_steps']] for n in METHODS]]),
             f"逐场计算每百占床人日换床，再对场景等权平均，门控换床率下降 {1-main[PRIMARY]['moves_per_100_patient_days']/main['current']['moves_per_100_patient_days']:.2%}。原模型总实际换床 {raw_moves['current']:.0f}，门控总实际换床 {raw_moves[PRIMARY]:.0f}（总计变化 {raw_moves[PRIMARY]/raw_moves['current']-1:+.2%}）。",
             "### 3.1 对原模型的唯一正式联合验收",
             paired_table(primary,PRIMARY),criterion_table(primary["acceptance"]),
             f"换床率比 {primary['comparisons_to_current'][PRIMARY]['moves_per_100_patient_days']['ratio']:.4f}，单侧95%上界 {primary['comparisons_to_current'][PRIMARY]['moves_per_100_patient_days']['ratio_upper_95']:.4f}。",
             "### 3.2 与三篇论文适配方法的配对差异",
             "固定门控减参考，方括号为双侧95%区间。Vancroonenburg 的原费用映射为132，开发集校准费用为36。",
             literature_table(primary),
             "### 队列门控相对固定1%预算的总体配对差异",
             diff_table(main_result["queue_vs_fixed"]),
             "### 3.3 分负荷与分规模",
             load_table(main_result),
             size_load_table(main_result),
             table([["床数","原→门控匹配率","原→门控换床率","原→门控高优先等待h"],*[[beds,
                      f"{x['summary']['current']['matching_rate']:.2%}→{x['summary'][PRIMARY]['matching_rate']:.2%}",
                      f"{x['summary']['current']['moves_per_100_patient_days']:.3f}→{x['summary'][PRIMARY]['moves_per_100_patient_days']:.3f}",
                      f"{x['summary']['current']['high_mean_wait_h']:.3f}→{x['summary'][PRIMARY]['high_mean_wait_h']:.3f}"] for beds,x in main_result["by_beds"].items()]]),
             "### 3.4 激增场景与固定预算模型的比较",
             metrics_table(surge["summary"]),
             diff_table(gate_vs_fixed),
             "同一激增分组相对原模型的配对界：",
             paired_table(surge["statistics"],PRIMARY),
             f"激增对原模型匹配差单侧95%下界 {100*surge_stats['matching_rate']['lower_95']:+.3f}pp，换床率比 {surge_stats['moves_per_100_patient_days']['ratio']:.3f}，单侧95%上界 {surge_stats['moves_per_100_patient_days']['ratio_upper_95']:.3f}。激增下换床率不增界{'通过' if main_result['surge_move_rate_nonincrease'] else '未通过'}。分负荷结果属于实验前在本地协议冻结的诊断分析。",
             f"激增加权等待差的单侧上界为 {surge_stats['weighted_wait_h_per_applicant']['upper_95']:+.3f}h，{'满足' if surge_stats['weighted_wait_h_per_applicant']['upper_95']<=.10 else '未满足'}预设+0.10h参考界。门控相对固定1%的匹配改善有正区间支持，换床差区间包含0。在总体而言，门控相对固定1%的匹配改善伴随平均加权等待略增。",
             "## 4. 容量配置敏感性",
             effect(sensitivity["summary"][PRIMARY],sensitivity["summary"]["current"]),
             metrics_table(sensitivity["summary"]),criterion_table(sensitivity["statistics"]["acceptance"]),
             load_table(sensitivity),size_load_table(sensitivity),
             "比例床位方案的激增负荷相对固定1%预算的配对差异：",
             diff_table(sensitivity_surge["queue_vs_fixed"]),
             "## 5. 第三个创新点扩展到最新数学模型",
             "既有分组排序只能直接处理权重、匹配计数与有限移动。现在预测成本随患者预计剩余时间与目标病区变化，必须保留会影响该成本的类别属性。本次将患者分成确定收治的在院者、严格高于录取截止分的申请者、截止分同分候选三种身份，并按照原病区、首选区及预计剩余时长分组。低于截止分的申请者排除。",
             r"定义整数 $x_{cg}$ 为患者类 $c$ 分配到病区 $g$ 的人数。必收类 $\sum_g x_{cg}=n_c$，截止分同分类 $\sum_g x_{cg}\le n_c$，各区 $\sum_c x_{cg}\le C_g'$，总剩余占床人数 $n'$ 固定。每条类到病区的分配边有共同 $(r_{cg},d_{cg},h_{cg})$，因此剩余 $R=\sum r_{cg}x_{cg}$、$D=\sum d_{cg}x_{cg}$、$H=\sum h_{cg}x_{cg}$。先固定患者后扣除各区已固定人数，得到剩余容量 $C_g'$，已固定患者的失配和预测成本最后作为常数加回。按类计数和按类人数还原个体的两个方向均保持目标和约束。",
             "### 5.1 已匹配旧患者的安全固定",
             "若已位于首选病区的旧患者被调出，考虑移回该区空位或与一名新调入该区的患者交换。该类调入者一定存在于没有空位的情况下，因为原有一位患者离开。返回后患者失配减少1，替换者最多新增1个失配，故失配数不增加。替换者为新人或已经移动的旧患者，换床人数严格减少。因此任何最少换床的最优方案均可固定已匹配旧患者。预测成本处于词典序第三层，允许其改变以获得更少换床。",
             "### 5.2 最小费用流证书与分组整数规划",
             "在不施加移动上限的类别运输网络中，按失配、移动、预测成本的整数词典序最小费用流求最优。若所得移动次数满足上限，则它也是带移动上限的问题中最少失配的最优解。若不满足，则在分组变量上用 CP-SAT 证明有界最优。得到 $D^*$ 后：若预算允许锁床最优 $D^0$，直接求锁床最优（移动为0）。若预算上界恰等于 $D^*$，已求得的失配最优参考同时达到最少移动及最低预测成本。若上界小于 $D^0$ 且参考仅用1次移动，零移动不可行，该参考的移动数已最优。其他情况通过分组 CP-SAT 精确求解预算内 $(R,D,H)$。最后保持同区旧床，其他患者逐区还原。所有分支要求可证明最优。",
             r"具体整数词典序系数：若 $B_H$ 为剩余成本绝对值总上界，则 $2B_H+1$ 严格超过任意两个可行解的预测成本差。又因移动与失配计数均不超过剩余人数 $n'$，可将 $(D,R,H)$ 编码为 $((n'+1)D+R)(2B_H+1)+H$，预算锁定后将 $(R,D,H)$ 编码为 $((n'+1)R+D)(2B_H+1)+H$。最小化该编码保留逐层优先关系。",
             "分组求解直接取得最新约束模型的精确词典序决策，前轮完整帕累托前沿算法针对原三目标问题。新算法没有枚举含预测成本的完整多维前沿。",
             "## 6. 精确等价性与效率验证",
             "随机500个小状态逐床穷举，20个受限移动循环，类别还原确定性及120/160床绑定移动上限的合成压力测试通过。",
             table([["场景","状态数","目标及审计记录一致","具体床位也一致"],*[[k,r["states"],r["equal_full_objective_and_audit"],r["identical_assignments"]] for k,r in zip(("独立确认","容量敏感性"),rec)]]),
             f"确认及容量敏感性中的 {exact_states} 个重放决策，{sum(sum(n for p,n in r['paths'].items() if 'bounded' in p or 'guarded' in p) for r in rec)} 个需要分组受限整数规划证明，其他决策由运输流及解析分支证明。",
             "计时使用固定预先选取的状态和三次重复，两算法交替执行。报告以单状态三次中位数汇总，并计算每个状态的加速比例后取中位数。120/160床为额外高负荷和激增滚动算法压力状态。",
             timing_table(timing),
             f"额外大规模压力轨迹原求解器回退数记录：{len(timing['unresolved_stress_trajectories'])} 个轨迹存在回退，未作为已证明的配对计时样本。",
             "### 受限移动分支的合成困难状态",
             "额外构造两个等容病区全部老患者不匹配、需要跨区交换的40/80/120/160床状态。不限移动的最少失配解超出换床上限，因而必须在最少失配参考阶段执行有界分组整数求解。无排队时预算允许最优移动数低于上限。分别检验有无排队和剩余预算，三次同机交替计时的目标与审计全部一致。",
             table([["床数","仍有排队","求解步骤","原中位ms","分组中位ms","加速倍数"],*[[c['beds'],"是" if c['visible_queue'] else "否","有界失配参考＋预算内求解" if c['path'].endswith('guarded') else "有界失配参考",f"{c['original_ms']:.3f}",f"{c['grouped_ms']:.3f}",f"{c['speedup']:.2f}"] for c in binding["cases"]]]),
             "这组上限真正绑定的困难状态的加速幅度低于多数真实属性滚动状态。加速收益依赖解析固定、流证书及类别规模，不能将普通状态的中位倍数推广到所有实例。",
             "### 6.1 使用精确算法执行整条调度轨迹",
             metrics_table({PRIMARY:main[PRIMARY],"压力门控（精确分组求解）":rolling_m}),
             "以下六项门槛以原始未门控模型 current 为共同参照。",
             criterion_table(rolling["acceptance"]),
             diff_table(rolling["against_cp_pressure"],"精确分组滚动−原CP-SAT门控滚动"),
             table([["加权等待非劣上界（h）","预设10000次bootstrap","250000次bootstrap（补充）","配对t上界（补充）"],
                    *[[name,f"{interval[key]['predeclared_10000_upper_95']:+.6f}",f"{interval[key]['bootstrap_250000_upper_95']:+.6f}",f"{interval[key]['paired_t_upper_95']:+.6f}"] for name,key in (("正式CP-SAT门控","primary_cp_sat"),("分组求解滚动","secondary_grouped_rolling"))]]),
             "加权等待非劣门槛为+0.10h。分组求解器在预先设定的10000次重采样下通过，但扩大重采样次数及配对t界结果越过该边界，属于临界的实际轨迹效果。相同决策状态的数学目标等价证明保持成立；需要如实报告滚动平局差异。",
             f"新算法在96个正式场景上实际滚动 {rolling['decisions']} 次，独立重算全部新轨迹状态，并对其中 {rolling['independent_checks']['same_state_cp_references']} 个新产生的状态调用原 CP-SAT 再获得完整目标证书。具体分配全过程一致的场景为 {rolling['identical_complete_trajectories']} 个。即使每个共同输入状态上的目标一致，等价解差异仍能导致独立运行的后续状态发生变化，因此报告实际轨迹效果。",
             "## 7. 验证范围与论文模型选择",
             f"新患者正式主实验{'达到全部预设总体门槛，可作为论文主方法的确认依据' if all_pass else '未达到全部预设总体门槛，需明确展示确认结果，不宜仅根据先前探索选择主方法'}。相对原模型，整套模型降低总体换床率。相对固定1%，门控提高激增匹配率，未证实进一步减少换床。最新精确分组法对固定数学目标有同状态等价证明，滚动实施的等待界较临界，正式效果比较仍以冻结CP-SAT门控结果为主。",
             "独立病例来自同一MIMIC-IV数据库且与旧候选互斥。同步申请、病区偏好与容量为模拟设定，历史时长作为入床后隐藏服务时长，不能直接据此推断真实医院调度结果。约束和组合法依赖五区同质床位及所有患者可进入所有病区。",
             "复现输入及结果：[protocol.json](protocol.json)、[validation.json](validation.json)、[statistics.json](statistics.json)、[exact_replay.json](exact_replay.json)、[exact_timing.json](exact_timing.json)、[exact_binding_timing.json](exact_binding_timing.json)、[exact_rolling.json](exact_rolling.json)、[interval_sensitivity.json](interval_sensitivity.json)。",
             "复现入口均位于 scripts/literature_benchmark。先运行 prepare_pressure_confirmation_cohort.py，run_pressure_confirmation.py confirmation 和 capacity_sensitivity，然后 verify_pressure_confirmation.py，pressure_exact_test.py，benchmark_pressure_exact_confirmation.py all，benchmark_pressure_binding.py。在含SciPy的环境运行 check_pressure_interval_sensitivity.py，最后 write_pressure_confirmation_report.py。"]
    path = OUT/"ICU压力自适应模型独立确认与精确算法报告.md"
    path.write_text("\n\n".join(parts)+"\n",encoding="utf-8")
    save(OUT/"summary.json",dict(primary=PRIMARY,clinical_subjects=len(fresh["profiles"]),validation=v,
                                 main=main_result,capacity_sensitivity=sensitivity,exact_replay=replay,exact_timing=timing["summary"],exact_binding_timing=binding,
                                 exact_rolling={k:val for k,val in rolling.items() if k!="runs"},interval_sensitivity=interval))
    print(path)


if __name__=="__main__":
    main()
