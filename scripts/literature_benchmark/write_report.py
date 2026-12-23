"""Generate the Chinese experiment report from validated, immutable result files."""
from __future__ import annotations

import random
from statistics import mean, median

import numpy as np

from run_experiment import OUT, load, save


def fmt(value,digits=2):
    return "—" if value is None else f"{value:.{digits}f}"


def pct(value):
    return "—" if value is None else f"{value*100:.2f}%"


def paired(result,a,b,metric):
    """Paired cluster bootstrap by external seed, preserving all three load tiers."""
    scenarios={s["id"]:s["scenario"] for s in result["scenarios"]}
    all_metrics={(r["scenario"],r["method"]):r["metrics"] for r in result["runs"]}
    by_seed={}
    individual=[]
    for sid,scenario in scenarios.items():
        x=all_metrics[sid,a][metric]
        y=all_metrics[sid,b][metric]
        if x is None or y is None:
            continue
        difference=x-y
        by_seed.setdefault(scenario["seed"],[]).append(difference)
        individual.append(difference)
    blocks=[mean(v) for v in by_seed.values()]
    rng=random.Random(1977)
    bootstrap=[mean(rng.choices(blocks,k=len(blocks))) for _ in range(5000)]
    return dict(a=a,b=b,metric=metric,mean_difference=mean(blocks),
                ci95=[float(np.quantile(bootstrap,.025)),float(np.quantile(bootstrap,.975))],
                blocks=len(blocks),paired_scenarios=len(individual),
                negative=sum(d<-1e-9 for d in individual),equal=sum(abs(d)<=1e-9 for d in individual),
                positive=sum(d>1e-9 for d in individual))


def table(rows,cols):
    text=["| "+" | ".join(cols)+" |","| "+" | ".join(["---"]*len(cols))+" |"]
    text.extend("| "+" | ".join(map(str,row))+" |" for row in rows)
    return "\n".join(text)


LABELS={"fcfs":"先到先得＋匹配","score_greedy":"评分贪心＋匹配","fixed_weighted":"固定加权 CP-SAT",
        "oreilly":"O’Reilly 规则适配","vancroonenburg":"Vancroonenburg（原费用映射）",
        "vancroonenburg_4":"Vancroonenburg（校准费用4）","vancroonenburg_12":"Vancroonenburg（校准费用12）",
        "current":"当前数学模型（词典序）","wan_adapt":"Wan 启发 NSGA-II（同域）",
        "age_250_d100":"等待年龄 β=0.25","age_500_d100":"等待年龄 β=0.5","age_1000_d100":"等待年龄 β=1.0",
        "stable_1":"换床代价1","stable_2":"换床代价2","duration":"预计失配时长",
        "age_duration":"等待＋预计失配时长","age_stable":"等待＋换床代价",
        "duration_stable":"预计失配时长＋换床代价","stable_half":"半单位换床代价",
        "strict_age":"严格原优先权下等待年龄","age_stable_half":"严格原优先权等待＋半单位换床代价",
        "short_stay_tie":"同优先权时预计短住优先","short_stay_stable_half":"预计短住优先＋半单位换床代价"}


def name(key):
    return LABELS.get(key,key)


def metrics_table(summary):
    return table([[name(k),fmt(m["weighted_wait_h_per_applicant"],3),fmt(m["high_mean_wait_h"],3),
                   fmt(m["p90_wait_h"],2),pct(m["admission_rate"]),pct(m["matching_rate"]),
                   fmt(m["moves"]),fmt(m["moves_per_100_patient_days"]),fmt(m["score_equal"])]
                  for k,m in summary.items()],
                 ["方法","加权等待小时/申请者↓","高优先平均截尾等待h↓","全员等待P90 h↓","入床率↑",
                  "时间加权匹配率↑","每场换床次数↓","每百占床人日换床↓","等权示意分↑"])


def main():
    o=load(OUT/"oreilly_original.json")
    v=load(OUT/"vancroonenburg_original.json")
    w=load(OUT/"wan_original.json")
    pilot=load(OUT/"pilot.json")
    calibration=load(OUT/"calibration.json")
    heldout=load(OUT/"held_out.json")
    followup=load(OUT/"followup.json")
    algorithms=load(OUT/"algorithm_comparison.json")
    validation=load(OUT/"validation.json")
    assert validation["status"]=="passed"
    selection=calibration["selection"]
    chosen=selection["chosen_model"]
    balance=selection["balanced_model"]
    baseline=heldout["summary"]["current"]
    chosen_summary=heldout["summary"][chosen]
    parts=[]
    parts.append("# ICU 文献模型复现和统一小规模对比实验\n\n本报告由已保存的实验结果生成，三个论文主方法的复现/适配、共同动态仿真、开发选择与独立试验池、精确前沿及求解效率均有独立校验。医疗属性为 MIMIC 历史三项评分和病区映射，申请流与服务时长为可复现模拟。")
    parts.append("## 1. 本轮结果摘要\n\n"
                 f"- 原文复现：O’Reilly 原例固定三策略 5 年×1000 次；Vancroonenburg 反应式数学模型的公开实例8子集；Wan 两阶段机制的合成数据重建。\n"
                 f"- 先导与校准：原30人属性池，10床，3种负荷×3种子；独立试验：此前扩展的60人属性池（与原30人主体不重叠），20床，3负荷×8种子，24小时。\n"
                 f"- 模型选择：开发场景首要指标选择 {name(chosen)}（{selection['chosen_config']}），平衡选择 {name(balance) if balance else '无满足约束的候选'}；在扩展池中的实际效果见第5节。\n"
                 f"- 校验：共同仿真 {sum(validation[s]['runs'] for s in ('pilot','calibration','held_out','followup'))} 条策略轨迹均通过患者守恒、床位唯一、原在院保护和换床预算检查；算法独立验证见第6节。")

    parts.append("## 2. 三篇文献的实际复现结果\n\n### 2.1 O’Reilly 等（2025）\n\n原文[论文全文](https://link.springer.com/article/10.1007/s10479-025-06553-4) §4.2 和算法4–5，按原五病区214床、类型到达率、病区相关离院概率、每日至多0/4/10次转区复现三种固定策略。以非首选病区人日和转区次数按此例成本计量。")
    values=[6.8177,5.7643,5.6983]
    rows=[]
    warm=o["exploratory_sensitivity"]["extra_90_day_warmup"]
    warm_runs=warm["results"] if isinstance(warm,dict) else warm
    for idx,(item,expected) in enumerate(zip(o["results"],values)):
        m=item["cost"]["mean"]
        ci=item["cost"]["normal_95_ci"]
        rows.append([item["max_transfers"],fmt(expected,4),fmt(m,4),f"[{fmt(ci[0],4)}, {fmt(ci[1],4)}]",
                     f"{100*(m/expected-1):+.2f}%",fmt(warm_runs[idx]["cost"]["mean"],4)])
    parts.append(table(rows,["最大转区数","原论文日均成本","空院起步复现","MC 95%区间","对原文差异","额外90天预热敏感性"])+
                 "\n\n策略成本排序一致，空院起步偏差约0.45%–0.53%，原文值在本次蒙特卡洛区间外。额外预热结果更接近，但作者初始化和并列规则仍不明确。另通过例1公开的决策后状态/成本微例44组校验。固定策略复现已运行；完整 ADP 训练和长期最优成本仍需额外实现。共同 ICU 对照只采用其固定分配机制适配，保留等待且禁止强行转出已有患者。")
    parts.append("### 2.2 Vancroonenburg 等（2016）\n\n[期刊页](https://doi.org/10.1007/s10479-013-1478-1)及[作者学位论文第2章](https://fspieksma.win.tue.nl/papers/PhDThesis_WimVancroonenburg.pdf)。反应式0–1整数模型按预计剩余住院时长、房间匹配罚值、多人房性别冲突及转房成本求解。使用[公开实例8](https://people.cs.kuleuven.be/~tony.wauters/wim.vancroonenburg/pas/testdata8.txt)的12房、14名患者子集，原整体数据的895人完整动态结果未在本轮重跑。两种手算状态均与遍历最优值相同。以下为子集实际逐日成本加转房成本（均计原权重单位），每个配置3种子。")
    rows=[]
    for acc in (0,2):
        for allow in (False,True):
            subset=[r for r in v["runs"] if r["acc"]==acc and r["allow_moves"]==allow]
            rows.append([acc,"允许" if allow else "禁止",len(subset),fmt(mean(r["realized_cost"] for r in subset)),fmt(mean(r["moves"] for r in subset))])
    parts.append(table(rows,["预计离院误差范围/天","转房","重复","子集累计实际罚值","转房次数"])+
                 "\n\n误差0的三种子复用相同确定性输入，不能视为独立随机样本。校验期间重新对照公开实例第73名患者的设备偏好并修复录入，表中为修正后实际运行结果。共同模型保留估计住院时长×病区失配费与转床成本，按最大原始优先权重先选择收治、未收治者进入共同等待队列。性别/普通病房设施约束在当前 ICU 设定中未启用。比较原费用映射132个两小时时段的转床罚值及开发池校准费用。前瞻式 Model 2 未纳入本轮，因为共同场景没有已知的未来计划入院者。")
    parts.append("### 2.3 Wan 等（2023）\n\n[论文原文](https://www.nature.com/articles/s41598-023-45777-x)。两阶段模型重建包含占床、择期延迟损失、急诊接收、延长住院、计划相似性及最大新增床位；手算2床3天例验证目标及扩容量。原文正文与参数表的择期人数口径存在差异，两种人数分别重建。使用24床、7日、共享急诊情景（泊松均值5/日，有限上界12）、公开参数及明确模拟病例，不等同法国医院原始病例。")
    rows=[]
    for item in w["results"]:
        stage=item["stage1"]["front"][item["selected_index"]]
        ext=item["extension_without_rescheduling"]
        recall=item["recall"]["front"]
        rows.append([item["n_elective"],pct(stage["f11"]),stage["elective_admitted"],fmt(stage["f12"]),
                     pct(stage["accepted_fraction"]),ext["f22"],", ".join(str((r["f21"],r["f22"],r["elective_admitted"])) for r in recall)])
    parts.append(table(rows,["择期候选数","一期占床率","一期择期收治","延期指标","急诊接收率","延长后原计划增床","重求解 (相同患者日,增床,择期) "])+
                 "\n\n合成重求解可减少额外床数，但会出现择期推迟/取消的取舍。原文的真实数据需向作者申请，因此本轮的数字只评价两阶段机制。共同对照中的 Wan 启发 NSGA-II 使用我们相同的病区分配变量与三目标，而原论文安排的是择期入院日期。标准 NSGA-II 另作算法基线。")

    parts.append("## 3. 统一指标与场景协议\n\n"
                 "所有策略以同一匿名患者、预生成申请时刻与隐藏服务长度运行。每位患者入床后才启动服务时钟，离床时刻=各法的真实入床时刻+同一患者隐藏服务时长；策略仅观察当前/既往化验、在床状态、共同预计时长和到达信息。普通病区来源的申请属于模拟。两小时网格，观察窗口24h；第24h不再额外执行一次调度。预计服务时长为4+⌊初始三项分/3⌋个两小时时段，隐藏时长再加上-2至2之间均匀抽取的整数扰动（最少1期），属于本轮模拟假设。化验轨迹为相对基线每2小时共7个可见快照，超出12小时后延用末次可见评分。病区偏好是由历史病区构造的模拟固定属性。\n\n"
                 "高优先级定义使用开发池首次三项评分的上四分位阈值，冻结为 **≥"+str(heldout["high_threshold"])+"分**。它是研究分层。每场M=2，最高可达占床、原在院保护和床位唯一均作为硬约束。\n\n"
                 "主要指标为申请后每时段的研究病情权重 $w=1+0.1s$ 与等待小时乘积之和，再除以全部申请者（含期末未入床者）。匹配率=首选病区占床人时/总占床人时。换床率=实际已有患者移动次数/占床患者日×100。入床率以全部申请者为分母。高优先级6h入床率只纳入具有足够观察期的申请者。\n\n"
                 "综合分示意采用四个分项：$1-A_W/(2.2\\times24)$、入床率、匹配率、$1-\\min(1,换床率/100)$，各截断到[0,1]；等权值为每项25%。另测等待、匹配、稳定性偏好权重。锚点为研究约定，均由统一原始指标计算，缺乏临床验证。评分合格首先要求硬约束通过。")
    load_rows=[]
    for level in ("low","medium","high"):
        cases=[s["scenario"] for s in heldout["scenarios"] if s["scenario"]["level"]==level]
        loads=[s["offered_load"] for s in cases]
        load_rows.append([level,cases[0]["application_count"],len(cases),fmt(mean(loads),3),f"{min(loads):.2f}–{max(loads):.2f}"])
    parts.append(table(load_rows,["负荷","新申请人数/场","种子数","需求床时/容量床时（均值）","范围"])+
                 "\n\n负荷指标以新申请者的完整需求服务时长计算，不含初始已在床者，也不同于实际床位利用率。模拟重复共用特征池，不能按患者重复次数计算独立临床样本数。数据独立复查发现扩展样本 E026 的历史病区回退信息在基线后出现，改用开发集10位同来源普通病区患者的首选病区众数 SICU（5/10）赋值。该值恰与原存档相同，所有已保存场景重新生成的摘要一致。模拟偏好的定义属于研究设定。")

    parts.append("## 4. 先导及改进选择（仅开发病例池）\n\n### 4.1 初始对比\n\n"+metrics_table(pilot["summary"])+
                 "\n\n先导中当前模型匹配改善伴随较多换床，因此增设了换床收益代价、等待年龄及预计失配时长的候选模型。更新年龄权重以24h为饱和尺度，并使用每新入床者最大0.1或0.2原始权重的差额保护。移动惩罚在同等新增收治目标下用失配或预计时长衡量是否值得移动。")
    parts.append("### 4.2 开发数据校准结果\n\n"+metrics_table(calibration["summary"])+
                 "\n\n实际冻结候选："+name(chosen)+"，"+str(selection["chosen_config"])+"。平衡候选："+(name(balance) if balance else "无合格候选")+
                 "。Vancroonenburg 的开发池选择为 "+name(selection["vancroonenburg_selected"])+"。\n\n模型选择规则："+selection["rule"]+"\n\n稳定性选择规则："+selection["balance_rule"]+"\n\n这些都是开发池估计量，下面使用与原30人主体不重叠的扩展池验证，模型和评价口径已冻结。")

    parts.append("## 5. 独立属性池动态对比（20床、24小时、24个配对场景）\n\n"+metrics_table(heldout["summary"])+
                 "\n\n上述均值以同数场景等权汇总，当前短期模拟可能在综合等待方面差异较小。扩展池真实属性来源为8位ICU模块、52位普通病区患者，原30位开发属性主体与之无重叠，该扩展池此前曾用于压缩研究，本轮独立于参数选择。")
    parts.append("### 资源利用与分层指标\n\n"+table([[name(k),pct(m["occupancy"]),fmt(m["high_p90_wait_h"]),pct(m["high_6h_rate"]),fmt(m["mean_decision_ms"])]
                  for k,m in heldout["summary"].items()],["方法","床位占用率","高优先等待P90h↓","高优先6h内入床率↑","决策平均ms"])+
                 "\n\n每场符合6h完整观察窗的高优先组只有少量患者，分层指标精度有限。所有未收治患者仍纳入截尾等待与收治率。")
    for level in ("low","medium","high"):
        ids={s["id"] for s in heldout["scenarios"] if s["scenario"]["level"]==level}
        subset=[r for r in heldout["runs"] if r["scenario"] in ids]
        rows=[]
        for method in heldout["summary"]:
            m=[r["metrics"] for r in subset if r["method"]==method]
            rows.append([name(method),fmt(mean(r["weighted_wait_h_per_applicant"] for r in m),3),pct(mean(r["admission_rate"] for r in m)),pct(mean(r["matching_rate"] for r in m)),fmt(mean(r["moves"] for r in m))])
        parts.append(f"### {level} 负荷（8个种子）\n\n"+table(rows,["方法","加权等待↓","入床率↑","匹配↑","换床次数↓"]))
    comparisons=[]
    for method in dict.fromkeys([chosen,balance,"score_greedy","oreilly",selection["vancroonenburg_selected"],"wan_adapt","stable_1"]):
        if not method or method=="current":
            continue
        for metric in ("weighted_wait_h_per_applicant","high_mean_wait_h","matching_rate","admission_rate","moves"):
            comparisons.append(paired(heldout,method,"current",metric))
    rows=[]
    for c in comparisons:
        rows.append([name(c["a"]),c["metric"],fmt(c["mean_difference"],4),
                     f"[{fmt(c['ci95'][0],4)}, {fmt(c['ci95'][1],4)}]",
                     f"{c['negative']}/{c['equal']}/{c['positive']}"])
    parts.append("### 配对差异与不确定性\n\n差为候选减当前模型。负差对等待、移动有利，正差对匹配、入床有利。95%区间按8个外生种子区组自助法（保留三个负荷，每次抽样5000次），避免同种子负荷当作独立样本。胜平负列为24个场景的负/平/正计数。此为小规模探索区间，未做临床推断及多重显著性声明。\n\n"+
                 table(rows,["方法","指标","配对均值差","95%区间","负/平/正"]))
    parts.append("### 综合评分权重敏感性\n\n"+table([[name(k),fmt(m["score_equal"]),fmt(m["score_waiting"]),fmt(m["score_matching"]),fmt(m["score_stability"])]
                 for k,m in heldout["summary"].items()],["方法","等权","等待优先","匹配优先","稳定优先"])+
                 "\n\n等权(0.25,0.25,0.25,0.25)，等待(0.55,0.15,0.20,0.10)，匹配(0.25,0.15,0.50,0.10)，稳定(0.25,0.15,0.15,0.45)。顺序为等待、收治、匹配、稳定。排名变化意味着真实目标间的取舍，综合分只为辅助对照。")

    parts.append("### 5.5 根据首轮负结果进行的第二轮探索\n\n初次独立属性池中，开发时选出的等待年龄候选未降低优先级加权等待，原始词典序规则仍是有竞争力的基线。现行模型把失配人数放在换床之前，容易为了很小的匹配改善而移动患者。利用新外部随机种子601–604，每档4个场景（仍为原扩展60个属性病例池），检验严格原优先权下等待年龄、半单位换床代价和同优先权时预计短住优先。此为见到首轮结果后的探索，完整报告全部候选；新场景不是新的独立患者集。\n\n"+metrics_table(followup["summary"]))
    followup_pairs=[]
    for method in ("stable_half","strict_age","age_stable_half","short_stay_tie","short_stay_stable_half"):
        for metric in ("weighted_wait_h_per_applicant","matching_rate","moves"):
            followup_pairs.append(paired(followup,method,"current",metric))
    parts.append(table([[name(c["a"]),c["metric"],fmt(c["mean_difference"],4),f"[{fmt(c['ci95'][0],4)}, {fmt(c['ci95'][1],4)}]"]
                          for c in followup_pairs],["后续探索方法","指标","配对均值差","种子区组95%区间"])+
                 "\n\n仅4个独立外生种子，区间作为探索性不确定性描述。观察到的分配改善应由新的病例和长时间真实可见输入进一步检验。")

    parts.append("## 6. 精确前沿与求解效率\n\n各个固定状态均使用原模型相同目标与可行域。全扫描、跳跃扫描、分组排序＋有限转区枚举以完整前沿为验收。完整参考由 CP-SAT 逐整数网格证明；前三个目标不改变。端到端耗时按同机3次测量中位数，包含具体床位复原。")
    eqrows=[]
    bounds=[]
    solver_summary=[]
    for case in algorithms["cases"]:
        full=[r for r in case["results"] if r["method"]=="full_cp" and r["task"]=="full_front"]
        jump=[r for r in case["results"] if r["method"]=="jump_cp" and r["task"]=="full_front"]
        grouped=[r for r in case["results"] if r["method"]=="group_exact"]
        tf,tj,tg=[median(r["runtime_seconds"] for r in group) for group in (full,jump,grouped)]
        eqrows.append([case["case"],f"{case['patients']}/{case['beds']}",case["M"],len(case["reference_vectors"]),
                       full[0]["subproblems"],jump[0]["subproblems"],fmt(tf*1000),fmt(tj*1000),fmt(tg*1000),fmt(tf/tg,1)])
        solver_summary.append(dict(case=case["case"],full_ms=tf*1000,jump_ms=tj*1000,group_ms=tg*1000,group_speedup=tf/tg,
                                   full_subproblems=full[0]["subproblems"],jump_subproblems=jump[0]["subproblems"]))
        for limit in (.15,.5):
            for method in ("jump_cp","nsga_standard","nsga_wan"):
                r=[x for x in case["results"] if x["method"]==method and x["task"]=="bounded_front" and x["time_limit"]==limit]
                bounds.append([case["case"],limit,method,pct(mean(x["coverage"] for x in r)),fmt(mean(x["hv_ratio"] for x in r),4),
                               fmt(mean(x["igd_plus"] for x in r),4),sum(x["exact_vectors"] for x in r),
                               sum(x["complete"] for x in r),fmt(median(x["runtime_seconds"] for x in r)*1000),sum(x["over_budget"] for x in r)])
    parts.append(table(eqrows,["状态","人/床","M","前沿点","完整网格","跳扫子问题","全扫ms","跳扫ms","分组精确ms","全扫/分组倍率"])+
                 "\n\n分组精确法对每个病区按原始权重选取可匹配者与溢出者，并按两组排序前缀直接计算各匹配水平的最高权重。允许少量移床时枚举可达的旧患者移动状态，对相同的剩余容量与移动数保留最少旧人失配的代表。适用当前同质床、简单失配人数及较小M的模型。额外预计时长目标、异质设备或年龄保护等扩展必须重新证明。\n\n"
                 "限时前沿使用相同物理归一化尺度，共同最大化空间超体积参考点-0.1；覆盖率为参考确切目标向量被找到的比例。NSGA-II 的全前沿命中不构成最优证明，故单独报告已证明完整数。限时为软上限，显式记录超时次数。\n\n"+
                 table(bounds,["状态","预算s","算法","覆盖率","HV比","IGD+","全点命中/3","证明完整/3","中位ms","超时/3"]))

    def describe_change(metric,a=chosen):
        m=heldout["summary"][a][metric]
        base=baseline[metric]
        return f"{fmt(base,3)} → {fmt(m,3)}（差{m-base:+.3f}）"
    short_delta=next(c for c in followup_pairs if c["a"]=="short_stay_tie" and c["metric"]=="weighted_wait_h_per_applicant")
    stable=heldout["summary"]["stable_1"]
    parts.append("## 7. 结论与验收范围\n\n"
                 f"冻结的等待候选 {name(chosen)} 在独立属性池中，加权等待为 {describe_change('weighted_wait_h_per_applicant')}，高优先级平均等待为 {describe_change('high_mean_wait_h')}，匹配率为 {pct(baseline['matching_rate'])} → {pct(chosen_summary['matching_rate'])}，换床次数为 {describe_change('moves')}。"
                 "首轮结果未支持将等待年龄候选作为统一最佳模型。\n\n"
                 f"换床代价1的候选使平均换床 {fmt(baseline['moves'])} → {fmt(stable['moves'])}，同时匹配 {pct(baseline['matching_rate'])} → {pct(stable['matching_rate'])}，提供清楚的匹配与稳定取舍。后续探索中的同优先权预计短住优先，使加权等待 {fmt(followup['summary']['current']['weighted_wait_h_per_applicant'],3)} → {fmt(followup['summary']['short_stay_tie']['weighted_wait_h_per_applicant'],3)}，差值 {short_delta['mean_difference']:+.4f}，4个种子区组95%区间 [{short_delta['ci95'][0]:+.4f}, {short_delta['ci95'][1]:+.4f}]。这个信号依赖本实验的模拟服务时长关系及事后设计的新场景，需要进一步确认。精确前沿方法的正确性与同域效率已有较直接的证据。\n\n"
                 f"独立验收记录：[validation.json](validation.json)；随机穷举 {validation['random_exact']['sorted_cases']} 个分组精确状态及 {validation['random_exact']['jump_cases']} 个跳扫状态；"
                 f"共同动态决策共 {sum(validation[s]['decision_steps'] for s in ('pilot','calibration','held_out','followup'))} 次，硬约束违例为0，记录回退 {sum(validation[s]['fallback_count'] for s in ('pilot','calibration','held_out','followup'))} 次。"
                 "\n\n实验属于短时、模拟队列与设计资源的研究，原模型和候选优化均有共同的实验口径。后续正式论文需扩展长期可见病情和服务时长估计、更多独立场景以及更强文献对照。\n\n"
                 "复现入口：`python scripts/literature_benchmark/run_experiment.py pilot|calibrate|test|algorithm|followup`，`python scripts/literature_benchmark/verify_experiment.py`，`python scripts/literature_benchmark/write_report.py`。三篇论文复现结果及指标原始数据均保存在本目录。")
    report="\n\n".join(parts)+"\n"
    (OUT/"ICU文献复现与小规模量化对比报告.md").write_text(report,encoding="utf-8")
    save(OUT/"summary.json",dict(selection=selection,held_out_summary=heldout["summary"],pairwise=comparisons,
                                  followup_summary=followup["summary"],followup_pairs=followup_pairs,
                                  exact_solver_summary=solver_summary,validation=validation))
    print("Report and summary written")


if __name__=="__main__":
    main()
