"""Research report for tie optimization and independent confirmation."""
from __future__ import annotations

from run_tie_optimization import OUT, BASE, RULES, load, save
from write_stability_report import table


NAMES={BASE:"原精确分组", "pressure_queue":"原CP-SAT压力门控", "current":"原未门控模型",
       "mean_short":"预计剩余时长优先", "fifo":"等待时间优先", "mean_short_fifo":"预计剩余时长＋等待", "repeat":"重复换床惩罚",
       "mean_short_repeat":"预计时长＋重复换床惩罚", "trunc_short":"24h预计占床优先", "trunc_short_fifo":"24h预计占床＋等待",
       "trunc_short_repeat":"24h预计占床＋重复换床", "lookahead":"短期预计失配成本", "correction":"未来纠错机会成本", "overflow":"首选区过载优先", "overflow_release":"首选区过载＋短期离院概率"}


def metrics(summary):
    return table([["方法","加权等待h↓","高优先等待h↓","换床/百占床人日↓","匹配率↑","入床率↑","重复换床/场↓"],
                  *[[NAMES.get(name,name),f"{m['weighted_wait_h_per_applicant']:.3f}",f"{m['high_mean_wait_h']:.3f}",f"{m['moves_per_100_patient_days']:.3f}",f"{m['matching_rate']:.3%}",f"{m['admission_rate']:.3%}",f"{m['repeat_moves']:.3f}"] for name,m in summary.items()]])


def paired(stats):
    rows=[["新−参考","平均差","单侧95%上界","单侧95%下界","双侧95%区间"]]
    for key,name,scale in (("weighted_wait_h_per_applicant","加权等待h",1),("moves_per_100_patient_days","换床率",1),
                           ("high_mean_wait_h","高优先等待h",1),("matching_rate","匹配（百分点）",100),
                           ("admission_rate","入床（百分点）",100),("repeat_moves","重复换床/场",1),("p90_wait_h","等待P90 h",1)):
        v=stats[key]
        rows.append([name,f"{v['difference']*scale:+.4f}",f"{v['upper_95']*scale:+.4f}",f"{v['lower_95']*scale:+.4f}",f"[{v['ci95'][0]*scale:+.4f},{v['ci95'][1]*scale:+.4f}]"])
    return table(rows)


def development(selection):
    a=selection["high_load_summary"]
    rows=[["候选","高负荷加权等待h","高负荷换床率","时间相对倍数","通过联合开发条件"]]
    rows.append([NAMES[BASE],f"{a[BASE]['weighted_wait_h_per_applicant']:.4f}",f"{a[BASE]['moves_per_100_patient_days']:.4f}","1.000","参照"])
    for n,c in selection["candidates"].items():
        rows.append([NAMES[n],f"{a[n]['weighted_wait_h_per_applicant']:.4f}",f"{a[n]['moves_per_100_patient_days']:.4f}",f"{c['time_ratio']:.3f}","通过" if c["joint_target_passed"] else "未通过"])
    return table(rows)


def load_table(stats,chosen):
    rows=[["负荷/规模","原→新加权等待h","原→新换床率","原→新高优先等待h","原→新匹配率"]]
    for name,x in stats["by_size_load"].items():
        a,b=x["summary"][BASE],x["summary"][chosen]
        rows.append([name,f"{a['weighted_wait_h_per_applicant']:.3f}→{b['weighted_wait_h_per_applicant']:.3f}",f"{a['moves_per_100_patient_days']:.3f}→{b['moves_per_100_patient_days']:.3f}",
                     f"{a['high_mean_wait_h']:.3f}→{b['high_mean_wait_h']:.3f}",f"{a['matching_rate']:.2%}→{b['matching_rate']:.2%}"])
    return table(rows)


def criteria(stats):
    labels=dict(high_waiting_reduction="高负荷加权等待差单侧95%上界<0",high_move_reduction="高负荷换床率差单侧95%上界<0",
                overall_matching="总体匹配差下界≥−0.5pp",overall_admission="总体入床差下界≥−0.5pp",overall_high_priority_wait="总体高优先等待差上界≤+0.10h",
                overall_weighted_wait="总体加权等待差上界≤+0.10h",same_state_time_ratio="特征＋求解同状态配对中位耗时倍数≤2")
    return table([["冻结确认标准","结果"],*[[labels[k],"通过" if value else "未通过"] for k,value in stats["acceptance"].items()]])


def speed_table(speed):
    return table([["求解方法","同状态数","特征＋求解中位ms","P95ms","相对原精确求解配对中位倍数"],
                  *[[NAMES.get(n,n),r["states"],f"{r['median_ms']:.4f}",f"{r['p95_ms']:.4f}",f"{r['median_paired_time_ratio']:.3f}"] for n,r in speed["summary"].items()]])


def main():
    protocol=load(OUT/"protocol.json")
    selection=load(OUT/"selection.json")
    chosen=selection["chosen"]
    dv=load(OUT/"development_validation.json")
    cv=load(OUT/"confirmation_validation.json")
    rv=load(OUT/"capacity_sensitivity_validation.json")
    cs=load(OUT/"confirmation_statistics.json")
    rs=load(OUT/"capacity_sensitivity_statistics.json")
    speed=load(OUT/"confirmation_timing.json")
    speed_r=load(OUT/"capacity_sensitivity_timing.json")
    interval=load(OUT/"interval_sensitivity.json") if (OUT/"interval_sensitivity.json").exists() else None
    high=cs["high_load_comparisons"][BASE]
    a=cs["high_load_summary"][BASE]; b=cs["high_load_summary"][chosen]
    reliable=cs["acceptance"]["high_waiting_reduction"] and cs["acceptance"]["high_move_reduction"]
    parts=["# ICU 精确求解器同价方案优化与独立验证",
           "## 1. 主要结论",
           f"开发集预选 {NAMES[chosen]}。新独立病例池 {cv['clinical']['profiles']} 名，正式 {cv['scenarios']} 个五天配对场景，高负荷/激增合并比较的病情加权等待 {a['weighted_wait_h_per_applicant']:.4f}→{b['weighted_wait_h_per_applicant']:.4f}h，换床率 {a['moves_per_100_patient_days']:.4f}→{b['moves_per_100_patient_days']:.4f}，高优先平均等待 {a['high_mean_wait_h']:.4f}→{b['high_mean_wait_h']:.4f}h。两项改善{'均得到预设单侧区间支持' if reliable else '尚未同时得到预设单侧区间支持'}。",
           f"原先三个优化目标、严格优先级与压力匹配预算在全部 {cv['replay']['verified_original_objectives']+rv['replay']['verified_original_objectives']} 个同状态新病例重放中保持一致。特征构造与求解合计配对中位时间倍数为 {speed['summary'][chosen]['median_paired_time_ratio']:.3f}，绝对中位耗时 {speed['summary'][chosen]['median_ms']:.4f}ms。",
           "## 2. 同价方案的第四层优化机制",
           "原精确分组求解器的原目标为严格收治优先权及局部匹配预算下词典序最小化换床数R、失配数D、预计失配成本H。两个结果有完全相同的R、D、H时，患者选择仍可能不同，后续住院时长和排队轨迹随之变化。实验将第四层成本T明确写进最小费用流/分组整数规划，固定前面所有目标，再最小化T。",
           "先前确认池中激增场景的诊断显示同分资格选择经常发生，原排序中患者ID并不提供医疗或等待价值。因此比较短住、FIFO、重复换床、短期失配、纠错机会及首选区过载等规则。",
           r"冻结选择的规则是 $T=\sum_{i\in A_t^{\rm cutoff}}(\operatorname{round}(10\widehat E[\min(L_i,12)])-a_i)$。$A_t^{\rm cutoff}$ 为实际入床且处在当前收治截止同分组的申请者，$L_i$ 为预计入床后服务时长（两小时一期），$a_i$ 为已等待期数。只根据旧356名开发病例按初始部分SOFA分组和首选区估计24小时内的平均占床期数，样本稀少时向同初始分层均值收缩（10个伪样本）。新收治时已占床时间为0；原H继续采用此前的完整条件平均剩余住院时间。",
           "整数权重意味着预计多占床2小时对应10个成本单位，而多等2小时减少1个单位的成本。多等待20小时可抵消一段两小时预计占床的差异。该权重在开发开始前固定。原先目标同价后，较短的预计占床时间有利于未来腾出床位，等待期数则使已等候较久的患者获得相对保护。所有同费用且可互换的患者再按等待时长和ID确定顺序。",
           r"在最低成本流中，截止同分类的等待成本通过平行的来源弧编码，选择同一患者类中最低费用的若干患者；按费用和等待顺序还原个体。对其他类别属性，继续按照原区、首选区和预计剩余时长以及需要的第四目标边系数分组。以整数权重使上层 H 的一个单位严格压过 T 的全部取值范围，保留其上R、D的词典序。费用大小超出安全整数范围时按目标逐层求解，且要求证明最优。",
           "因第四层只打破原目标平局，它不能更改同状态的最大可达占床、原始权重、匹配预算、换床数和失配预测成本。整条滚动轨迹的匹配、等待和换床仍需实证验收。",
           "## 3. 开发与冻结选择",
           "将前一次独立确认的1264名病例作为本轮规则开发池，使用12个新开发种子、40/80床、四负荷，共96组。旧356名历史开发病例仍是预测数据的唯一来源。高负荷指1.40和2.40两档，选型要求合并高负荷匹配与入床差≥−0.5pp，高优先等待增量≤0.1h，全体加权等待增量≤0.1h，高负荷平均换床至少降2%且加权等待至少降0.025h，特征求解时间倍数≤2。符合者最小化等待和换床相对比率的较差者。",
           development(selection),
           f"冻结选择 {NAMES[chosen]}。开发联合条件合格 {len(selection['qualified'])} 种：{', '.join(NAMES[n] for n in selection['qualified'])}。后续病例和事件结果未参与选择。",
           "## 4. 第三批新病例的正式确认",
           "第三批来自历史前5500名候选之后的第5501–8500名候选，先前两批均按源数据重构验证，包含不完整候选在内患者级零重叠。当前评分为凝血、肝、肾三项0–12分，7个相对时点，缺失或历史离院后末值携带。模拟同步到达与真实历史剩余住院时长结合，隐藏实际服务时长。未模拟个体设备及隔离禁配。",
           "正式使用24个新事件种子，40/80床，每两小时求解、五天，四种负荷。选定规则同默认精确分组、FIFO、原CP-SAT门控、原未门控模型配对对比。配对种子区组bootstrap 25000次；联合主效应要求合并高/激增负荷的等待与换床差单侧95%上界均小于0，以及总体非劣门槛。区间仅反映本固定病例池的模拟事件波动。",
           "### 4.1 合并高负荷（高、激增）结果",
           metrics(cs["high_load_summary"]),paired(high),criteria(cs),
           "### 4.2 全部负荷结果及原模型参照",
           metrics(cs["summary"]),paired(cs["comparisons"][BASE]),
           "新同价规则相对于原CP-SAT压力门控的全负荷配对差异：",
           paired(cs["comparisons"]["pressure_queue"]),
           "### 4.3 负荷与规模的分层结果",
           load_table(cs,chosen),
           "激增负荷单独配对差异（新规则减默认精确）：",
           paired(cs["by_load"]["surge"]["against_default"]),
           "## 5. 病区容量敏感性",
           "按开发病区需求比例配置80床，使用另8个种子、高及激增16组场景。",
           metrics(rs["high_load_summary"]),paired(rs["high_load_comparisons"][BASE]),criteria(rs),load_table(rs,chosen),
           "## 6. 精确性与运行时验证",
           f"九种规则通过180个随机实际床状态的逐床穷举（180×9），含160床、1200名同分申请者及大整数分阶段回退测试。开发回放、正式及容量敏感性验证均重算患者守恒、床位容量、原目标、累计预算和第四层实际费用。开发决策 {dv['decisions']} 次，正式 {cv['decisions']} 次，容量敏感性 {rv['decisions']} 次。",
           table([["阶段","同状态原目标与审计全相同","实际分配完全相同","第四目标严格改善","第四目标持平"],*[[n,x['verified_original_objectives'],x['identical_assignments'],x['strictly_improved_fourth_cost'],x['equal_fourth_cost']] for n,x in (("正式",cv['replay']),("容量敏感性",rv['replay']))]]),
           "计时采用实验前固定的三种子、各高/激增负荷四个时期，三次轮换执行。包含决策时特征生成，不包含外部验证或状态重建的共同工作。原CP-SAT门控作为额外性能参考。",
           speed_table(speed),speed_table(speed_r),
           "原组合同价优化仍是可证明的四层整数优化，通常通过最小费用流证明，必要时采用分组CP-SAT。较低层的预测量与等待量只选择原先精确最优的解。赋床和真实未来路径可能因同价选择而变化，滚动性能须单独报告。",
           "## 7. 研究结论",
           ("正式同价规则在高负荷下两项指标均具有预设区间支持，可以作为原精确求解器的增强规则。" if reliable else "开发时两项改善成立，新患者独立实验中尚未同时确认高负荷等待和换床的统计改善。保留优化机制及数学等价证明，展示点估计和区间，不能据开发阶段结果直接声称稳定提升两项目标。"),
           "第三批患者与前两批候选不重叠，仍属于同一MIMIC-IV数据库的完整病例便利抽样。到达和病区配置为模拟条件，住院时长的反事实变化未建模。所有实验只在当前同质床位及共同可行域下成立。",
           "复现与验收记录：[protocol.json](protocol.json)、[selection.json](selection.json)、[development_validation.json](development_validation.json)、[confirmation_validation.json](confirmation_validation.json)、[confirmation_statistics.json](confirmation_statistics.json)、[confirmation_timing.json](confirmation_timing.json)、[capacity_sensitivity_statistics.json](capacity_sensitivity_statistics.json)。"]
    if interval:
        rows=[["合并高负荷差值","25000次预设上界","250000次bootstrap上界","配对t单侧上界"]]
        for area,v in interval.items():
            rows.append([area,f"{v['predeclared_upper']:+.5f}",f"{v['more_draws_upper']:+.5f}",f"{v['t_upper']:+.5f}"])
        parts.extend(["### 补充区间敏感性",table(rows)])
    path=OUT/"ICU精确求解器同价方案优化与独立验证报告.md"
    path.write_text("\n\n".join(parts)+"\n",encoding="utf-8")
    save(OUT/"summary.json",dict(selected=chosen,development=selection,confirmation=cs,capacity_sensitivity=rs,
                                 validation=dict(development=dv,confirmation=cv,capacity_sensitivity=rv),timing=speed["summary"],capacity_timing=speed_r["summary"],interval_sensitivity=interval))
    print(path)


if __name__=="__main__":
    main()
