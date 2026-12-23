"""Combined report for two independent tie-selection experiments."""
from __future__ import annotations

from run_tie_refinement import OUT, PRIOR, BASE, FIRST, REF_RULES, load, save
from write_stability_report import table


NAMES={BASE:"原精确分组",FIRST:"第一轮截尾占床＋等待", "preserve_previous":"保留旧方案＋第一轮成本", "preserve_fifo":"保留旧方案＋等待优先",
       "static_short":"扩大历史池的静态短住预测", "static_short_fifo":"扩大历史池的静态短住＋等待", "trend_short":"可见病情趋势短住",
       "trend_short_fifo":"可见病情趋势短住＋等待", "preserve_correction":"默认保护＋未来纠错成本", "static_correction":"扩大历史池＋纠错成本",
       "static_lookahead":"扩大历史池＋短期失配成本", "preserve_overflow_release":"默认保护＋首选区过载与短期离院概率"}


def metrics(summary):
    return table([["方法","病情加权等待h↓","高优先等待h↓","换床/百占床人日↓","匹配率↑","入床率↑","重复换床/场↓"],
                  *[[NAMES.get(n,n),f"{v['weighted_wait_h_per_applicant']:.4f}",f"{v['high_mean_wait_h']:.4f}",f"{v['moves_per_100_patient_days']:.4f}",f"{v['matching_rate']:.3%}",f"{v['admission_rate']:.3%}",f"{v['repeat_moves']:.3f}"] for n,v in summary.items()]])


def paired(row,reference="原精确分组"):
    keys=(("weighted_wait_h_per_applicant","加权等待h",1),("moves_per_100_patient_days","换床率",1),("high_mean_wait_h","高优先等待h",1),
          ("matching_rate","匹配（百分点）",100),("admission_rate","入床（百分点）",100),("repeat_moves","重复换床/场",1))
    return table([[f"新−{reference}","差值均值","单侧95%上界","单侧95%下界","双侧95%区间"],
                   *[[name,f"{row[k]['difference']*scale:+.4f}",f"{row[k]['upper_95']*scale:+.4f}",f"{row[k]['lower_95']*scale:+.4f}",
                      f"[{row[k]['ci95'][0]*scale:+.4f}, {row[k]['ci95'][1]*scale:+.4f}]"] for k,name,scale in keys]])


def criteria(v):
    labels=dict(high_waiting_reduction="高负荷加权等待差的单侧95%上界<0",high_move_reduction="高负荷换床差的单侧95%上界<0",
                overall_matching="总体匹配下界≥−0.5pp",overall_admission="总体入床下界≥−0.5pp",overall_high_priority_wait="总体高优先等待上界≤+0.1h",
                overall_weighted_wait="总体加权等待上界≤+0.1h",same_state_time_ratio="同状态特征与求解耗时比≤2")
    return table([["冻结标准","结果"],*[[labels[k],"通过" if a else "未通过"] for k,a in v["acceptance"].items()]])


def by_load(stats,chosen):
    rows=[["床数/负荷","默认→新加权等待h","默认→新换床率","默认→新高优先等待h","默认→新匹配率"]]
    for label,m in stats["by_size_load"].items():
        a,b=m[BASE],m[chosen]
        rows.append([label,f"{a['weighted_wait_h_per_applicant']:.3f}→{b['weighted_wait_h_per_applicant']:.3f}",f"{a['moves_per_100_patient_days']:.3f}→{b['moves_per_100_patient_days']:.3f}",
                     f"{a['high_mean_wait_h']:.3f}→{b['high_mean_wait_h']:.3f}",f"{a['matching_rate']:.2%}→{b['matching_rate']:.2%}"])
    return table(rows)


def timing_table(a):
    return table([["求解器","同状态数","特征＋求解中位ms","P95ms","配对中位时间倍数"],*[[NAMES.get(n,n),c["states"],f"{c['median_ms']:.4f}",f"{c['p95_ms']:.4f}",f"{c['median_paired_time_ratio']:.3f}"] for n,c in a["summary"].items()]])


def main():
    first=load(PRIOR/"confirmation_statistics.json")
    first_r=load(PRIOR/"capacity_sensitivity_statistics.json")
    protocol=load(OUT/"protocol.json")
    old=load(OUT/"selection.json")
    chosen_info=load(OUT/"certified_selection.json");chosen=chosen_info["chosen"]
    proof=load(OUT/"certificate_validation.json")
    c=load(OUT/"certified_confirmation_statistics.json");r=load(OUT/"certified_capacity_sensitivity_statistics.json")
    cv=load(OUT/"certified_confirmation_validation.json");rv=load(OUT/"certified_capacity_sensitivity_validation.json")
    t=load(OUT/"certified_confirmation_timing.json");tr=load(OUT/"certified_capacity_sensitivity_timing.json")
    interval=load(OUT/"certified_interval_sensitivity.json")
    f=load(OUT/"certified_development_timing.json")
    h=c["high_load_comparisons"][BASE];hr=r["high_load_comparisons"][BASE]
    a=c["high_load_summary"][BASE];b=c["high_load_summary"][chosen]
    ok=c["acceptance"]["high_waiting_reduction"] and c["acceptance"]["high_move_reduction"]
    rows=[["候选","开发加权等待减少h","开发换床降幅","证书前耗时倍数","证书后耗时倍数","联合开发条件"]]
    for n,v in chosen_info["candidates"].items():
        rows.append([NAMES[n],f"{v['wait_drop']:+.4f}",f"{v['move_drop']:+.2%}",f"{old['candidates'][n]['time_ratio']:.3f}",f"{v['time_ratio']:.3f}","通过" if v["qualified"] else "未通过"])
    parts=["# ICU 精确分组求解同价选择优化：两轮独立验证与证书加速",
           "## 1. 主要研究结论",
           f"第二轮冻结的 {NAMES[chosen]} 在第四批全新病例的高/激增合并组中，加权等待 {a['weighted_wait_h_per_applicant']:.4f}→{b['weighted_wait_h_per_applicant']:.4f}h，换床率 {a['moves_per_100_patient_days']:.4f}→{b['moves_per_100_patient_days']:.4f}（变化 {b['moves_per_100_patient_days']/a['moves_per_100_patient_days']-1:+.2%}）。两项同时改善的统计主目标{'通过' if ok else '未通过'}。证书加速后的规则在同状态下维持原三项优化目标，并减少了纯同价方案的任意变更。",
           "第一轮独立确认与第二轮完全分开保留。第一轮用第三批1323名病例，第二轮将第三批转为开发数据，新增第四批1265名病例独立确认。所有新患者候选均与更早候选在患者源ID级不存在重叠。",
           "## 2. 第一轮结果（保留未通过结论）",
           "在先前1264名病例的新事件场景上比较12种候选，选出短期占床加等待成本。随后用第三批从第5501–8500名源候选中取得的1323名病例、24个种子和192场景独立确认。",
           metrics(first["high_load_summary"]),paired(first["high_load_comparisons"][BASE]),criteria(first),
           "第一轮高负荷匹配率提高0.0376个百分点，高优先等待点估计下降0.0357h，等待差区间包含0。高负荷总体加权等待点估计略增，换床率下降但区间包含0。比例病区容量的敏感性中降低等待而增加换床。没有证实两项共同改善。完整记录见[第一轮研究报告](../icu_tie_optimization/ICU精确求解器同价方案优化与独立验证报告.md)。",
           "第一轮默认精确解的11520个状态中，只有637次能够严格优化新增第四成本，另有192个状态虽然第四成本相同但产生了不同具体床号选择。这提示需要保护已达到第四目标的默认方案，减少无意的轨迹改变。",
           "## 3. 第二轮数学及算法改进",
           "将原精确求解器输出记为x0。在原始严格优先权、匹配预算与词典序(R,D,H)均达到最优的解集合内，增加第四层T。若x0的T已是最低值，则保留x0的完整床号；只有发现T严格更低的原目标同价方案，才采用它。由此等价目标仍然得到精确解，且任何分配变化都有明确第四目标改善。",
           r"第四层的下界来自 $q$ 个必须录取的截止同分患者的最小录取代价之和。对含重复搬床和预计错区成本的候选，还可加上不能移动的旧错区患者最低保留成本及不可避免的重复转床成本下界。其他成本非负。若默认方案达到此下界，则它已在原目标最优集合内达到第四目标最优，直接跳过额外求解。若未达到，则仍求精确T并在T相等时保留默认。",
           "默认T达到所算下界时可直接跳过额外求解。未达到下界则执行精确第四层求解，只有严格改善才换用新方案，相等时保留默认求解器返回的具体床位。",
           "### 3.1 更充足的短期占床预测",
           "原H的剩余住院时长预测始终固定于更早356名开发病例。新的第四成本可使用前两批共2332名历史病例训练。对初始三项评分分组与首选区估计24小时内预计占床期数，向同评分组均值收缩20例。趋势候选再按截至当前可见评分与初始评分的变化方向收缩25例。它们不使用未来评分、真实离院状态或实际隐藏服务长度。",
           "短期占床预测单独用第一批1068名训练、第二批1264名验证。RMSE/MAE以两小时为单位。随后才对全部2332名拟合，第三批及第四批均不参与预测训练。",
           table([["可见相对期","原356粗分组 RMSE","356人分区截尾 RMSE","扩大池静态 RMSE","扩大池趋势 RMSE"],*[[e,*[f"{v[k]['rmse']:.4f}" for k in ("prior356_coarse","prior356_zone","static","trend")]] for e,v in protocol["forecast"]["validation"]["by_elapsed"].items()]]),
           "短期预测误差改善幅度有限。预测用于第四层择优，不能直接保证真实等待时间下降。",
           "### 3.2 第二轮开发及等价加速复测",
           "把第一轮的1323名测试病例作为新开发池，另使用12个事件种子，96组40/80床四档负荷实验。比较10种默认保护、静态/趋势短住、纠错及失配成本规则。要求高与激增合并平均等待至少降低0.025h、平均换床至少降低2%，两个互不重叠种子半组方向都不变差，匹配、等待和速度保障满足。",
           table(rows),
           f"没有候选完全满足开发联合门槛。按实验前冻结的备选规则选择两项均有点估计改善且保障通过的最佳候选 {NAMES[chosen]}，保持其仅为方向性候选的身份。所选规则开发集高负荷等待下降 {chosen_info['candidates'][chosen]['wait_drop']:.4f}h，换床率下降 {chosen_info['candidates'][chosen]['move_drop']:.2%}。",
           r"最终选择采用静态24小时内预计占床与等待成本 $T=\sum_{i\in A_t^{\rm cutoff}}[\operatorname{round}(10\widehat E[\min(L_i,12)])-a_i]$，仅作用于当前截止同分且获得新床的患者，其他原目标先锁定。$a_i$ 是当前等待两小时期数。静态预测只依赖初始评分组与首选区。相同T时保留原精确解。",
           f"速度证书只替换求解过程，开发轨迹的实际分配不变。重新核对选中规则原开发状态 {proof['proof']['identical_selected_trajectory_states']} 个完全同床号，另核对原默认状态 {proof['proof']['base_states_checked']} 个。冻结证书后的选型，再进入第四病例池。",
           "## 4. 第四批病例独立确认",
           "固定第8501–11500名源候选获得1265名完整病例，前三批8500名候选（含不完整患者）以及原始排除框均不重叠。主实验24个新事件种子、40/80床、四档负荷、每场120小时，高及激增目标需求床时比为1.40及2.40。主比较为冻结规则与原精确分组；第一轮规则和其他指定的默认保护规则保留作为对照。每个方法共享病例、服务时长和到达事件，区间按事件种子整簇配对重采样。",
           "### 4.1 高及激增合并结果",
           metrics(c["high_load_summary"]),paired(h),criteria(c),
           "第二轮规则与第一轮规则在同一第四病例池的高负荷配对比较：",
           paired(c["high_load_comparisons"][FIRST],"第一轮成本"),
           "第二轮方案相对第一轮成本的等待和换床差均未证明改善。第二轮的正式对照是原精确分组求解器，不能将其正向换床结果归结为比第一次新增成本更有效。",
           "### 4.2 全负荷及分层",
           metrics(c["summary"]),paired(c["comparisons"][BASE]),by_load(c,chosen),
           "激增负荷单独配对结果：",paired(c["by_load"]["surge"]["against_default"]),
           "### 4.3 需求比例容量敏感性",
           "另八个种子，80床按开发需求比例配置，仅高和激增负荷。",
           metrics(r["high_load_summary"]),paired(hr),criteria(r),
           by_load(r,chosen),
           "比例配置中单独的高负荷档换床率上升，激增档下降。合并效果须结合这两种负荷解释。",
           "## 5. 第四成本的正确性及加速证据",
           "原同价求解器通过180×9逐床穷举。默认保护包装器通过1170次逐床检查和8640次旧状态回放；下界证书通过2250随机比较和8640旧状态回放，证书前后所有具体床号、预算、T和历史一致。",
           table([["第四病例状态重放","原目标/预算一致","默认方案保持","严格改善T才变化","新规则自身状态重新求解原目标"],
                  *[[label_,x["replay"]["exact_original_states"],x["replay"]["same_assignments"],x["replay"]["strict_improvements"],x["replay"]["candidate_own_states"]] for label_,x in (("正式",cv),("容量敏感性",rv))]]),
           "同状态计时含第四层特征生成和求解，交替三次中位。",
           timing_table(t),"比例容量敏感性计时：",timing_table(tr),
           "独立复核再次运行未加速的默认保护包装器，第四批正式及容量敏感性 12480 个新规则状态的实际床位、目标、预算审计和第四成本均与证书版一致。",
           f"正式验证共 {cv['decisions']} 次调度，容量敏感性 {rv['decisions']} 次。所有轨迹指标、优先级、可行性、累计预算和第四成本均重新核算。",
           "## 6. 补充区间敏感性",
           table([["高负荷配对差","25000次预设上界","250000次上界","配对t单侧上界"],*[[name,f"{v['predeclared_upper']:+.5f}",f"{v['more_draws_upper']:+.5f}",f"{v['t_upper']:+.5f}"] for name,v in interval.items()]]),
           "## 7. 最终判断",
           ("第二轮高负荷等待及换床的两项区间标准均通过，可以将新同价成本作为原精确求解的改进。" if ok else "两次新的独立确认均未支持高负荷加权等待和换床同时下降。第二轮取得了较强的换床改善，但等待时间未获同步改善证据。原精确模型作为总体目标的正式主求解方法保持竞争力；将新增第四成本作为具有明确取舍的可选方案，展示独立数据，不把开发结果包装成确认结果。"),
           "所有数学保证仍依赖当前状态的全床可分配与同区床位同质。历史真实属性与模拟到达/入住服务时钟组合的研究结果不能推断真实医院干预效果。区间只反映固定病例属性池中事件种子变化。",
           "相关结果：[certified_protocol.json](certified_protocol.json)、[certified_selection.json](certified_selection.json)、[certificate_validation.json](certificate_validation.json)、[certified_confirmation_statistics.json](certified_confirmation_statistics.json)、[certified_confirmation_validation.json](certified_confirmation_validation.json)、[certified_confirmation_timing.json](certified_confirmation_timing.json)、[certified_capacity_sensitivity_statistics.json](certified_capacity_sensitivity_statistics.json)。"]
    path=OUT/"ICU同价选择两轮优化与独立确认报告.md"
    path.write_text("\n\n".join(parts)+"\n",encoding="utf-8")
    save(OUT/"summary.json",dict(chosen=chosen,first_confirmation=first,first_capacity=first_r,refinement_selection=chosen_info,certificate_validation=proof,
                                confirmation=c,capacity=r,validation=dict(confirmation=cv,capacity=rv),timing=t["summary"],capacity_timing=tr["summary"],interval=interval))
    print(path)


if __name__=="__main__":
    main()
