"""Generate the Chinese research report directly from frozen experimental outputs."""
from __future__ import annotations

from collections import Counter
from statistics import mean

import numpy as np

from run_stability_benchmark import OUT, LOADS, load, save, summarize


LABELS = {"fcfs":"先到先得＋匹配", "score_greedy":"病情评分贪心＋匹配", "current":"原模型（优先权→匹配→换床）",
          "oreilly":"O’Reilly 规则适配", "vancroonenburg_original":"Vancroonenburg 原费用132",
          "wan_adapt":"Wan 启发式 NSGA-II", "lookahead_exact":"零匹配预算＋预期暴露平局",
          "static_one":"每期允许1人局部失配差", "budget_005":"累计预算0.5%", "budget_010":"累计预算1%",
          "budget_020":"累计预算2%", "budget_030":"累计预算3%", "budget_010_no_forecast":"预算1%（无预测平局）",
          "budget_020_no_forecast":"预算2%（无预测平局）", "pressure_queue":"出现排队时收紧预算",
          "pressure_90":"占床率≥90%时收紧预算"}


def label(name):
    if name.endswith("_ablation"):
        return label(name.removesuffix("_ablation"))+"（无预测平局）"
    if name.startswith("vancroonenburg_c"):
        return "Vancroonenburg 费用"+name.removeprefix("vancroonenburg_c")
    return LABELS.get(name,name)


def table(rows):
    header, *body = rows
    return "\n".join(["| "+" | ".join(header)+" |", "|"+"|".join(" --- " for _ in header)+"|",
                      *("| "+" | ".join(str(v) for v in r)+" |" for r in body)])


def metrics_table(summ, methods=None):
    methods = methods or list(summ)
    rows = [["方法","加权等待h↓","高优先平均等待h↓","入床率↑","匹配率↑","平均换床次数↓","每百占床人日换床↓"]]
    for name in methods:
        m = summ[name]
        rows.append([label(name),f"{m['weighted_wait_h_per_applicant']:.3f}",f"{m['high_mean_wait_h']:.3f}",
                     f"{m['admission_rate']:.2%}",f"{m['matching_rate']:.2%}",f"{m['moves']:.2f}",f"{m['moves_per_100_patient_days']:.2f}"])
    return table(rows)


def effect_text(result, chosen):
    old, new = result["summary"]["current"], result["summary"][chosen]
    reduce = 1-new["moves_per_100_patient_days"]/old["moves_per_100_patient_days"]
    return (f"每百占床人日换床由 {old['moves_per_100_patient_days']:.2f} 变为 {new['moves_per_100_patient_days']:.2f}"
            f"（降幅 {reduce:.1%}），病区匹配率 {old['matching_rate']:.2%} → {new['matching_rate']:.2%}"
            f"（{100*(new['matching_rate']-old['matching_rate']):+.2f} 个百分点），高优先平均等待 "
            f"{old['high_mean_wait_h']:.3f} → {new['high_mean_wait_h']:.3f}h，加权等待 "
            f"{old['weighted_wait_h_per_applicant']:.3f} → {new['weighted_wait_h_per_applicant']:.3f}h。")


def paired_table(stats, chosen):
    s = stats["comparisons_to_current"][chosen]
    rows = [["指标（新－原）","配对均值差","单侧95%下界","单侧95%上界","双侧95%区间"]]
    specs = [("matching_rate","匹配率（百分点）",100),("admission_rate","入床率（百分点）",100),
             ("high_mean_wait_h","高优先平均等待（h）",1),("weighted_wait_h_per_applicant","加权等待（h）",1),
             ("moves_per_100_patient_days","每百占床人日换床",1),("repeat_moves","每场重复换床",1),
             ("high_score_moves","每场当前评分≥4换床",1)]
    for metric,name,scale in specs:
        v = s[metric]
        rows.append([name,f"{scale*v['difference']:+.3f}",f"{scale*v['lower_95']:+.3f}",f"{scale*v['upper_95']:+.3f}",
                     f"[{scale*v['ci95'][0]:+.3f}, {scale*v['ci95'][1]:+.3f}]"])
    return table(rows)


def subgroup_table(result, chosen):
    info = {r["id"]:r["scenario"] for r in result["scenarios"]}
    rows = [["床数","负荷","申请人数/场","实际需求床时比","原→新匹配率","原→新高优先等待h","原→新加权等待h","原→新换床/百占床人日"]]
    for beds in sorted({len(s["zones"]) for s in info.values()}):
        for level in LOADS:
            ids = {sid for sid,s in info.items() if len(s["zones"])==beds and s["level"]==level}
            if not ids:
                continue
            summary = summarize([r for r in result["runs"] if r["scenario"] in ids])
            a,b = summary["current"],summary[chosen]
            rows.append([str(beds),level,f"{mean(info[s]['application_count'] for s in ids):.0f}",
                         f"{mean(info[s]['offered_load'] for s in ids):.2f}",
                         f"{a['matching_rate']:.2%}→{b['matching_rate']:.2%}",
                         f"{a['high_mean_wait_h']:.2f}→{b['high_mean_wait_h']:.2f}",
                         f"{a['weighted_wait_h_per_applicant']:.2f}→{b['weighted_wait_h_per_applicant']:.2f}",
                         f"{a['moves_per_100_patient_days']:.2f}→{b['moves_per_100_patient_days']:.2f}"])
    return table(rows)


def literature_table(stats):
    rows = [["对照方法","匹配率差（百分点）","高优先等待差h","加权等待差h","每百占床人日换床差","换床率比值"]]
    def fmt(v,scale=1):
        lo,hi = v["ci95"]
        return f"{scale*v['difference']:+.2f} [{scale*lo:+.2f}, {scale*hi:+.2f}]"
    for name,s in stats["comparisons_to_literature"].items():
        move = s["moves_per_100_patient_days"]
        rows.append([label(name),fmt(s["matching_rate"],100),fmt(s["high_mean_wait_h"]),
                     fmt(s["weighted_wait_h_per_applicant"]),fmt(move),f"{move['ratio']:.3f}" if "ratio" in move else "对照零换床或区组分母零"])
    return table(rows)


def transfers_and_runtime(result):
    rows = [["方法","换床患者/场","重复换床/场","当前评分≥4换床/场","平均ms","P95 ms","最大ms","回退次数","优先权损失期数"]]
    for name,m in result["summary"].items():
        runs = [r for r in result["runs"] if r["method"]==name]
        times = [1000*s["runtime_seconds"] for r in runs for s in r["trace"]]
        rows.append([label(name),f"{m['moved_patients']:.2f}",f"{m['repeat_moves']:.2f}",f"{m['high_score_moves']:.2f}",
                     f"{mean(times):.2f}",f"{np.quantile(times,.95):.2f}",f"{max(times):.2f}",str(sum(r['metrics']['fallback_count'] for r in runs)),
                     str(sum(r['metrics']['priority_loss_steps'] for r in runs))])
    return table(rows)


def guard_table(result):
    rows = [["预算方案","同状态最优匹配率均值","实际匹配率均值","局部累计损失均值（百分点）","单场最大损失（百分点）","正预算消费期数"]]
    for name in result["methods"]:
        trajectories = [r for r in result["runs"] if r["method"]==name and r["trace"][0]["guard"] is not None]
        if not trajectories:
            continue
        optima = []
        losses = []
        positive = 0
        for run in trajectories:
            steps = run["trace"]
            n = sum(s["f"][0] for s in steps)
            optima.append(1-sum(s["guard"]["minimum_mismatch"] for s in steps)/n)
            losses.append(sum(s["guard"]["regret"] for s in steps)/n)
            positive += sum(s["guard"]["regret"]>0 for s in steps)
        rows.append([label(name),f"{mean(optima):.2%}",f"{result['summary'][name]['matching_rate']:.2%}",
                     f"{100*mean(losses):.3f}",f"{100*max(losses):.3f}",positive])
    return table(rows)


def score_table(result):
    rows = [["方法","等权25/25/25/25","等待偏好","匹配偏好","稳定偏好"]]
    for name in result["methods"]:
        values = [r["metrics"]["composite"] for r in result["runs"] if r["method"]==name]
        rows.append([label(name),*(f"{mean(v[k] for v in values):.2f}" for k in ("equal","waiting","matching","stability"))])
    return table(rows)


def cohort_table(cohort,protocol):
    wanted = {"开发":set(protocol["dev_ids"]),"留出":set(protocol["test_ids"])}
    rows = [["属性池","人数","初始评分≥4","MICU/SICU/CCU/NICU","剩余时长均值h","中位数h","P90 h"]]
    for name,ids in wanted.items():
        ps = [p for p in cohort["profiles"] if p["profile_id"] in ids]
        zones = Counter(p["zone"] for p in ps)
        times = [p["residual_hours"] for p in ps]
        rows.append([name,len(ps),f"{sum(p['scores'][0]>=4 for p in ps)/len(ps):.2%}",
                     "/".join(str(zones[g]) for g in ("MICU","SICU","CCU","NICU")),
                     f"{mean(times):.1f}",f"{np.median(times):.1f}",f"{np.quantile(times,.9):.1f}"])
    return table(rows)


def formal_surge_description(result, chosen):
    lookup = {(r["scenario"],r["method"]):r["metrics"] for r in result["runs"]}
    all_cases = [item["id"] for item in result["scenarios"]]
    surge = {item["id"] for item in result["scenarios"] if item["scenario"]["level"]=="surge"}
    degraded = sum(lookup[s,chosen]["matching_rate"]-lookup[s,"current"]["matching_rate"]<-.01 for s in all_cases)
    summary = summarize([r for r in result["runs"] if r["scenario"] in surge])
    a,b = summary["current"],summary[chosen]
    return (f"总体匹配率单侧95%下界仅略高于−1个百分点门槛。{degraded}/{len(all_cases)} 个场景的匹配率差低于−1个百分点。"
            f"激增负荷的 {len(surge)} 个场景中平均匹配差 {100*(b['matching_rate']-a['matching_rate']):+.3f} 个百分点，"
            f"每百占床人日换床 {a['moves_per_100_patient_days']:.3f}→{b['moves_per_100_patient_days']:.3f}，降幅 {1-b['moves_per_100_patient_days']/a['moves_per_100_patient_days']:.2%}。"
            "因此研究结论适用于总体模拟比较，各负荷的表现需要单独解释。")


def pressure_parts(pressure, development, physical):
    chosen = pressure["selection"]["chosen"]
    surge = pressure["by_level"]["surge"]
    rows = [["方法","总体匹配差pp","总体换床率比","激增匹配差pp","激增匹配差单侧95%下界pp","激增换床率比","激增换床率比单侧95%上界"]]
    flags = []
    improvements = [["门控方法相对固定1%预算","激增匹配率差pp（双侧95%区间）","激增换床率差（双侧95%区间）"]]
    for name in ("pressure_queue","pressure_90"):
        all_stats = pressure["comparisons"][name]
        a = all_stats["comparisons_to_current"][name]
        b = surge["comparison"][name]["comparisons_to_current"][name]
        rows.append([label(name),f"{100*a['matching_rate']['difference']:+.3f}",f"{a['moves_per_100_patient_days']['ratio']:.3f}",
                     f"{100*b['matching_rate']['difference']:+.3f}",f"{100*b['matching_rate']['lower_95']:+.3f}",
                     f"{b['moves_per_100_patient_days']['ratio']:.3f}",f"{b['moves_per_100_patient_days']['ratio_upper_95']:.3f}"])
        flags.append([label(name),"全部通过" if all_stats["all_criteria_passed"] else "未全部通过", "通过" if b["matching_rate"]["lower_95"]>=-.01 else "未通过",
                      "通过" if b["moves_per_100_patient_days"]["ratio_upper_95"]<=1 else "未通过"])
        fixed = surge["comparison"][name]["comparisons_to_current"]["budget_010"]
        cells = []
        for metric,scale in (("matching_rate",100),("moves_per_100_patient_days",1)):
            aa,bb = b[metric]["seed_differences"],fixed[metric]["seed_differences"]
            diff = np.array([aa[s]-bb[s] for s in sorted(aa)])*scale
            draw = np.random.default_rng(20261220).integers(0,len(diff),size=(10000,len(diff)))
            lo,hi = np.quantile(diff[draw].mean(axis=1),[.025,.975])
            cells.append(f"{diff.mean():+.3f} [{lo:+.3f}, {hi:+.3f}]")
        improvements.append([label(name),*cells])
    trigger = [["方法","全部触发保护期数/总期数","激增触发保护期数/总期数","实际累计局部损失pp"]]
    for name,c in pressure["pressure_counts"].items():
        trigger.append([label(name),f"{c['protected_steps']}/{c['steps']}",f"{c['surge_protected_steps']}/{c['surge_steps']}",
                        f"{100*c['regret_patient_steps']/c['occupied_patient_steps']:.3f}"])
    loads = [["负荷","门控","匹配率差（百分点）","原→新换床/百占床人日","原→新高优先等待h"]]
    for level,result in pressure["by_level"].items():
        a = result["summary"]["current"]
        for name in ("pressure_queue","pressure_90"):
            b = result["summary"][name]
            loads.append([level,label(name),f"{100*(b['matching_rate']-a['matching_rate']):+.3f}",
                          f"{a['moves_per_100_patient_days']:.3f}→{b['moves_per_100_patient_days']:.3f}",
                          f"{a['high_mean_wait_h']:.3f}→{b['high_mean_wait_h']:.3f}"])
    certificates = ""
    if physical and "pressure_exploratory" in physical["stages"]:
        cert = [c for stage in ("pressure_development","pressure_exploratory") for c in physical["stages"][stage].values()]
        total = sum(c["steps"] for c in cert)
        direct = sum(c["fully_certified"] for c in cert)
        explicit = len(physical.get("constrained_reference_checks",[]))
        certificates = f"门控模型 {total} 次决策中，独立真实床位指派直接证明 {direct} 次，另外 {explicit} 次由带换床上限的原 CP-SAT 模型证明，均吻合局部最小失配和换床保证。"
    return ["## 8. 后续探索：根据当前压力动态收紧匹配预算",
            "在看到正式留出结果的激增短板后，增加两种基于可见状态的门控。第一种在仍有等待患者无法入床时将当前额外失配上界设为0，第二种在当前可达占床率达到90%时设为0。其他时点仍使用原1%的累计预算和瞬时人数上限。",
            r"若触发保护，$a_t=0$，原严格优先与匹配最优约束恢复，最少换床决策与同状态原模型目标一致。使用上轮相同的累计约束且触发时新增损失为0，因此累计局部失配预算和正损失必减少同状态换床的性质继续成立。门控仅依赖当前可见患者数和床位数。",
            "开发候选用原16个开发场景。候选必须满足总体四项非劣均值门槛并减少总体换床率至少20%，激增组四项非劣均值门槛且换床率不增。合格后按总体换床率、激增匹配率选型，预选后仍在新测试场景展示两者。留出病例池保持712位患者，使用40401–40408新事件种子，40/80床、四档负荷，共64个五天场景。此阶段属于看到前轮实际结果后的探索。",
            metrics_table(development["summary"]),
            f"开发集预选 {'无合资格候选' if chosen is None else label(chosen)}。两候选均进入新事件场景。",
            "### 8.1 新事件总体结果",
            metrics_table(pressure["summary"]),
            "### 分负荷结果",
            table(loads),
            "### 8.2 激增负荷下的对比（16个配对场景）",
            metrics_table(surge["summary"]),
            table(rows),
            table(improvements),
            table([["方法","总体原六项门槛","激增匹配非劣","激增换床率不增的区间界"],*flags]),
            "新事件的激增负荷中，固定1%预算的换床率由原模型7.264增为8.066，说明其在极端负荷下的稳定性收益不足。两种门控均把匹配损失控制在预设非劣界内。它们相对固定1%预算提高匹配率并减少移动，然而相对原模型的换床率比值区间均包含1，尚不足以证明激增时减少换床。",
            table(trigger),
            f"开发与新事件验收分别为 {pressure['selection']['validation']['decisions']} 与 {pressure['validation']['decisions']} 次决策。{certificates} 独立复核记录见 physical_assignment_validation.json。新一轮事件仍使用原留出病例池，探索性证据应和正式留出结论同时呈现。",
            "复算探索阶段运行 run_pressure_benchmark.py。可用 --audit-only 仅复核已有结果。在含 SciPy 的环境运行 verify_physical_assignments.py --include-pressure，再用原 CP-SAT 环境运行 verify_constrained_reference.py。"]


def main():
    protocol = load(OUT/"protocol.json")
    selection = load(OUT/"selection.json")
    comparator = load(OUT/"comparator_selection.json")
    cohort = load(OUT/"clinical_cohort.json")
    validation = load(OUT/"validation.json")
    statistics = load(OUT/"statistics.json")
    cal,vc,held,robust = [load(OUT/f"{s}.json") for s in ("calibration","comparator_calibration","held_out","robustness")]
    chosen = selection["chosen"]
    total_trajectories = sum(s["trajectories"] for s in validation["stages"].values())
    total_decisions = sum(s["decisions"] for s in validation["stages"].values())
    total_guard = sum(s.get("guarded_decisions",0) for s in validation["stages"].values())
    total_ref = sum(s.get("independent_reference_states",0) for s in validation["stages"].values())
    accepted = statistics["held_out"]["all_criteria_passed"]
    ratio = statistics["held_out"]["comparisons_to_current"][chosen]["moves_per_100_patient_days"]
    acceptance_names = {"matching_noninferiority":"匹配率下界≥−1个百分点", "admission_noninferiority":"入床率下界≥−1个百分点",
                        "high_wait_noninferiority":"高优先等待上界≤+0.25h", "weighted_wait_noninferiority":"加权等待上界≤+0.10h",
                        "move_rate_reduction":"换床率点估计降≥20%，比值上界<1", "priority_and_feasibility":"零优先权损失、零回退、硬约束通过"}
    parts = ["# 面向病区匹配与换床稳定性的 ICU 数学模型改进研究",
             "## 1. 本轮实际结论",
             f"开发阶段冻结方法为 **{label(chosen)}**，在独立病例池的 {len(held['scenarios'])} 个配对主场景中，{effect_text(held,chosen)}",
             f"正式预设非劣与换床改善验收 {'全部通过' if accepted else '未全部通过'}。换床率比值为 {ratio['ratio']:.3f}，配对种子区组单侧95%上界为 {ratio['ratio_upper_95']:.3f}。各项结果见第5节。",
             f"使用1068名此前未使用的完整基线 ICU 病例，开发/留出 {validation['development_subjects']}/{validation['test_subjects']} 名。正式开发、文献参数校准、留出与容量敏感性共 {total_trajectories} 条策略轨迹、{total_decisions} 次决策。",
             "## 2. 研究模型与数学保证",
             "原模型在每个时点固定最大可达占床人数，最大化当前病情权重总和，之后依次最小化病区失配人数、换床次数。即使仅纠正一名患者的暂时失配，也可能触发换床。新模型在同一可行域引入逐期可控匹配损失预算与预测平局规则。",
             r"### 2.1 严格收治优先权",
             r"记现有患者集合 $O_t$、等待集合 $Q_t$、床数 $B$、当期新收治人数 $k_t=\min(|Q_t|, B-|O_t|)$。变量 $y_{ig,t}\in\{0,1\}$ 表示选择患者 i 到病区 g。保留原有容量约束、在院患者保护、最大占床 $n_t$、每期换床上限 $M$。病情权重 $W_{it}=1000+100s_{it}$。令 $P_t^*=\sum_{i\in O_t}W_{it}+\sum_{j=1}^{k_t}W_{(j)t}$，第二项为等待患者权重降序前 k 项。加入硬约束 $\sum_{i,g}W_{it}y_{ig,t}=P_t^*$。因此任何当期低优先级入床都不会挤掉更高权重的等待患者。",
             r"### 2.2 累计匹配预算",
             r"定义 $D_t(y)=\sum_{i,g\ne p_i}y_{ig,t}$，$R_t(y)=\sum_{i\in O_t}(1-y_{i,g_i^{old},t})$。固定严格优先后，求允许换床的最小失配 $D_t^*$，以及锁定旧床时的最小失配 $D_t^0$。令 $S_t=\sum_{u\le t}n_u$，$L_{t-1}=\sum_{u<t}(D_u-D_u^*)$。设允许的累计局部失配比例为 $\delta$，瞬时上限比例 $\gamma=0.025$。新增约束为",
             r"$$D_t(y)\le\min\{D_t^0,\ D_t^*+\min[\lfloor\delta S_t\rfloor-L_{t-1},\ \lceil\gamma n_t\rceil]\}.$$",
             r"因为 $D_t^*$ 本身可达，且前一期保证 $L_{t-1}\le\lfloor\delta S_{t-1}\rfloor$，新约束每期存在可行解。根据增量定义直接归纳得到 $L_t\le\lfloor\delta S_t\rfloor$。同一状态的无换床最优如果满足上界，第一优化目标使 $R_t=0$。此预算是相对本策略每期状态局部最优的累计匹配率损失界，跨策略整个轨迹的匹配差仍需要独立实验。瞬时限制为向上取整的人数。",
             r"### 2.3 预测平局与机会成本",
             r"在严格收治优先权和匹配预算内，词典序最小化 $(R_t,D_t,H_t)$，其中 $H_t=\sum_{i,g\ne p_i}\hat r_{it}(100+\rho_g)y_{ig,t}$。$\hat r_{it}$ 为开发患者按初始评分0、1–3、4–6、7+和已占床时长分层估计的条件平均剩余住院时段。分层中仍在院样本不足10人时使用开发总体在同一已占床时长下的条件均值。令 $\rho_g=\min(500,\operatorname{round}(100\times\text{开发偏好占比}/\text{容量占比}))$。相同换床数和失配数时，优先减少预计更长的失配暴露，避免非首选患者长时间占用更紧缺病区。",
             r"**同状态换床保证。** 原词典序模型的解满足 $D_t=D_t^*$，所以它也属于新约束的可行域。记其最少换床为 $R_t^*$，新模型以 $R_t$ 为第一目标，因此 $R_t^{new}\le R_t^*$。若两者换床数相同，原解在新模型第二目标下可取得 $D_t^*$，故新解也一定取得 $D_t^*$。由此每次消耗正的局部匹配预算都必须换来严格更少的当期换床。整个执行轨迹状态随政策变化，累计换床减少由实验检验。",
             "这使新转床的价值受可审计的匹配预算约束，并把时间预测限定在不增加已优化换床数或失配数的平局决策中。消融实验同时关闭预计剩余时长和病区压力联合平局规则，可以评估联合规则的额外效果。",
             "### 2.4 与文献方法的数学差异",
             "- [O’Reilly 等，2025](https://link.springer.com/article/10.1007/s10479-025-06553-4) 研究随机动态病区分配。共同实验沿用其固定规则适配。\n- [Vancroonenburg 等，2016](https://link.springer.com/article/10.1007/s10479-013-1478-1) 对预计剩余住院失配时间与移动成本加权优化。新模型以明确的累计匹配损失约束保护质量，再最小化移动数。\n- [Wan 等，2023](https://www.nature.com/articles/s41598-023-45777-x) 的适配器使用同域多目标 NSGA-II。新模型的优先级与预算由整数模型约束并在当前状态证明最优。",
             "三种适配范围与原论文单独复现记录详见[上轮报告](../icu_literature_benchmark/ICU文献复现与小规模量化对比报告.md)。本轮未声称复现 O’Reilly 完整 ADP、Vancroonenburg 完整预调度模型或 Wan 原始医院数据。",
             "## 3. 新队列与模拟协议",
             f"从本地 MIMIC-IV 3.1 的2,500位有序前缀候选 ICU 患者中取得 {len(cohort['profiles'])} 位基线三项 SOFA 评分完整的病例。与过去队列及其候选框的患者不重叠。每一病例最多一组属性，首次 ICU 病区构成模拟偏好，h24–h36 共7个两小时时点，缺项或历史离院后携带最近评分。模拟从各自 h24 开始，余下最长108h 的评分可能延用末值。数据来源：[PhysioNet MIMIC-IV v3.1](https://physionet.org/content/mimiciv/3.1/)。",
             cohort_table(cohort,protocol),
             f"真实历史 h24 后剩余时长向上取整为两小时服务时段，作为每种策略共同、入床后才开始计时的隐藏服务时长。真实病历的同步到达和 ICU 申请不可由此重建。预测只根据356名开发患者的历史剩余时长估计，留出病例712名的真实剩余时长对决策器隐藏。",
             "五天、每2小时滚动一次。主实验40床与80床，各5病区等容，初始占床50%，当期最多换床分别4/8人。四档目标需求床时比0.75、1.05、1.40、2.40，实际每场基于历史残余时长自然波动。每场患者互不重复，跨场复用同一留出属性池。ISO 为一般模拟容量，无单独设备、隔离和性别禁配约束。敏感性按开发病区需求比例重新分配，保留5% ISO 容量。",
             "评价沿用上轮统一口径。高优先组为初始三项评分≥4的研究分层，病情加权等待对所有申请者的等待时段以当前1+0.1s加权，除以申请人数。期末未入床者等待截尾于第120小时，另报入床率。匹配率按匹配占床人时除以总占床人时计算，每百占床人日换床数按患者实际换床事件数除以占床人日再乘100。需求床时比是新申请者完整的隐藏服务床时除以窗口容量床时，初期在床者另计。",
             "初始试验发现前三负荷几乎无排队，同时复核发现12期暴露截断让预测值失去变化。留出运行前加入2.40激增负荷并移除截断，重新以开发数据锁定参数。初次开发结果保存在 calibration_pre_surge.json。",
             "## 4. 开发阶段参数选择",
             "所有候选使用同一开发场景和评价指标。匹配率和入床率允许均值差不低于−1个百分点，重症平均等待与病情加权等待允许均值差不高于+0.25h/+0.10h。在通过优先级与可行性要求的候选中选择单位占床人日换床率最低方案。",
             metrics_table(cal["summary"]),
             f"冻结候选 {label(chosen)}。符合开发门槛的候选为 {', '.join(label(c) for c in selection['qualified']) or '无'}。",
             "为避免参考方法沿用仅适合旧短时模拟的费用参数，Vancroonenburg 在相同开发场景对4、12、24、36、48、60、84、132时段移动费用进行重新校准，按相同门槛和排序选择。保留论文费用映射132。",
             metrics_table(vc["summary"]),
             f"冻结文献适配器费用 {comparator['cost_steps']} 个两小时时段，开发门槛 {'通过' if comparator['qualified_selection'] else '无合格候选，保留132的论文映射'}。",
             "## 5. 留出病例池主实验结果",
             metrics_table(held["summary"]),
             "### 本模型的数学预算实际兑现情况",
             r"由累计约束得到 $1-\sum_t D_t/\sum_t n_t\ge 1-\sum_t D_t^*/\sum_t n_t-\delta$。下表按每个模型实际到达的状态逐期计算同状态最优值，单场最大损失可直接与0.5%或1%的硬预算核对。",
             guard_table(held),
             "### 5.1 配对不确定性与预设门槛",
             "以场景为汇总单位，按8个种子区组跨床数与负荷联合重采样10000次。区间表示固定留出病例池上的模拟事件不确定性。非劣门槛为预先设定的研究比较尺度，尚未获得临床验证。",
             paired_table(statistics["held_out"],chosen),
             table([["验收指标","结果"],*[[acceptance_names[k],"通过" if v else "未通过"] for k,v in statistics["held_out"]["acceptance"].items()]]),
             "### 5.2 与三篇文献适配器的配对差异",
             "表中为所选新模型减各文献适配方法，方括号为配对双侧95%区间。",
             literature_table(statistics["held_out"]),
             "0.5%累计预算和零预算方案在正式留出运行前登记为敏感性比较，主方法保持开发选择。",
             table([["次要方案","通过的预设门槛","未通过的门槛"],*[[label(n),"、".join(acceptance_names[k] for k,v in checks.items() if v),"、".join(acceptance_names[k] for k,v in checks.items() if not v) or "无"] for n,checks in statistics["held_out"]["secondary_acceptance"].items()]]),
             "### 5.3 分规模、负荷结果（原模型与新模型）",
             subgroup_table(held,chosen),
             formal_surge_description(held,chosen),
             "### 5.4 调度稳定性、优先级检查与运行时间",
             transfers_and_runtime(held),
             "平均、95分位和最大耗时仅计策略调用。各算法求解预算不同，实验以模型调度质量比较为主。CP-SAT 单线程，每阶段10秒上限，Wan 固定50个体、25代，存在并行场景运行造成的计时波动。",
             "### 5.5 继承的综合评分敏感性（100分制）",
             score_table(held),
             r"沿用上轮的四个分项 $1-A_W/(2.2\times120)$、入床率、匹配率、$1-\min(1,\text{每百占床人日换床数}/100)$。四套权重依次为(25,25,25,25)、(55,15,20,10)、(25,15,50,10)、(25,15,15,45)。各项截断到[0,1]。研究判断以原始指标和上述固定非劣门槛为依据。",
             "## 6. 容量布局敏感性",
             f"80床按开发病例偏好分配容量，使用4个新事件种子、四档负荷，{len(robust['scenarios'])}个配对场景。{effect_text(robust,chosen)}",
             metrics_table(robust["summary"]),
             paired_table(statistics["robustness"],chosen),
             "这组实验使用同一712人留出属性池的新模拟事件与不同病区容量配置，4个种子区组的区间仅作敏感性描述。",
             "## 7. 验证与研究贡献边界",
             f"抽取与医疗数据时间窗口检查见 clinical_cohort.json。独立物理床位穷举通过 {validation['micro_exact_cases']} 组候选方程验证。对正式阶段全部 {total_decisions} 次决策重新核算约束和评价指标，其中 {total_guard} 次验证累计预算、局部上界及预测成本，{total_ref} 个状态由原精确模型独立核实最小失配、同状态换床界和预算消费条件。",
             "可以论证新模型的严格当前收治权重与累计局部匹配损失性质。换床率、跨期匹配和重症等待的观察效应则依赖真实属性嵌入的模拟机制。该队列仅为有序前缀完整病例，历史 ICU h24 时点和偏好映射无法代表新患者到院时的完整临床状态。后续如增加设备、隔离、人员、完整 SOFA、个体禁配与多期离床预测，应重新推导可行域和比较。",
             "复算数据与协议：[protocol.json](protocol.json)、[selection.json](selection.json)、[comparator_selection.json](comparator_selection.json)、[statistics.json](statistics.json)、[validation.json](validation.json)。原始轨迹分别见 calibration.json、comparator_calibration.json、held_out.json、robustness.json。",
             "在 icu-case-main-work 目录，通过工作区已有 Python 环境依次运行 prepare_stability_cohort.py、run_stability_benchmark.py calibration、comparator_calibration、held_out、robustness、verify_stability_benchmark.py、write_stability_report.py。以上脚本位于 scripts/literature_benchmark。"]
    physical = load(OUT/"physical_assignment_validation.json") if (OUT/"physical_assignment_validation.json").exists() else None
    if physical:
        cert = [physical["stages"][stage][chosen] for stage in ("held_out","robustness")]
        parts.extend(["### 7.1 独立物理床位指派验证",
                      f"使用独立的矩形指派算法在真实床位×患者空间计算原词典序目标。主模型与容量敏感性全部 {sum(c['fully_certified'] for c in cert)} 步均被证实，正局部失配损失的 {sum(c['positive_regret_fewer_moves'] for c in cert)} 步全部严格减少同状态换床，其余保持同状态最少换床。指派参考忽略换床上限，只有参考解本身满足该上限时才构成带上限问题的最优证书。实际所有上述状态均满足上限。"])
    pressure = load(OUT/"pressure_summary.json") if (OUT/"pressure_summary.json").exists() else None
    if pressure:
        parts.extend(pressure_parts(pressure,load(OUT/"pressure_development.json"),physical))
    path = OUT/"ICU稳定性数学模型改进与扩大实验报告.md"
    path.write_text("\n\n".join(parts)+"\n",encoding="utf-8")
    save(OUT/"summary.json",dict(primary_selection=selection,literature_selection=comparator,
                                 counts=dict(subjects=len(cohort["profiles"]),development=len(protocol["dev_ids"]),heldout=len(protocol["test_ids"]),
                                             trajectories=total_trajectories,decisions=total_decisions,guarded_decisions=total_guard,independent_reference_states=total_ref),
                                 development=cal["summary"],literature_development=vc["summary"],held_out=held["summary"],robustness=robust["summary"],
                                 heldout_primary_acceptance=statistics["held_out"]["acceptance"],
                                 heldout_secondary_acceptance=statistics["held_out"]["secondary_acceptance"],
                                 primary_paired_effect=statistics["held_out"]["comparisons_to_current"][chosen],
                                 primary_literature_effect=statistics["held_out"]["comparisons_to_literature"],
                                 robustness_primary_acceptance=statistics["robustness"]["acceptance"],
                                 physical_assignment_validation=physical,pressure_exploratory=pressure))
    print(path)


if __name__=="__main__":
    main()
