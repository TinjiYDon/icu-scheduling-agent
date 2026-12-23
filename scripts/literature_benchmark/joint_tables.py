"""Aggregate comparisons and a post-hoc sensitivity to resolving severity ties."""
import csv
import json
from statistics import mean
from recourse_archive import load,sha,ROOT
OUT=ROOT/"icu_joint_windows"
NAMES=dict(base="原模型",chance="预测筛选",immediate="直接交换",recall="优先补回",
           forecast="多指标预测",reserved="多指标预测并补回",unanimous="零预测超时",
           fixed="固定匹配轨迹",timing="调整换床时刻",first_only="时刻固定并改善首次匹配",
           joint="回区窗口并交换收治",joint_first="完整联合",**{"return":"调整回区时刻"})
ORDER=["base","chance","immediate","recall","forecast","reserved","unanimous","fixed","timing","return","joint","first_only","joint_first"]
RATE="moves_per_100_patient_days"


def main():
    sensitivity={}
    out=[]
    for phase,tag,file in [("development","开发","certified"),("independent","独立","oracle")]:
        doc=load(OUT/(phase+"_summary.json"))
        assert doc["validation"]=="passed" and all(sha(OUT/n)==v for n,v in doc["sources"].items())
        assert doc["protocol"]==sha(OUT/"protocol.json")
        with (OUT/(file+".jsonl")).open() as f:
            next(f)
            opt=list(map(json.loads,f))
        sensitivity[phase]={}
        for layout,label in [("equal","等容量"),("proportional","比例容量")]:
            group=[r for r in opt if r["layout"]==layout]
            methods=doc[layout]["methods"]
            assert len(group)==doc[layout]["scenes"]
            sensitivity[phase][layout]={}
            for name in ORDER:
                if name not in methods:
                    continue
                r=methods[name];m=r["metrics"];people=r["persons"]
                out.append([tag,label,len(group),"基线" if name=="base" else "预知未来" if name in ORDER[7:] else "在线",
                            NAMES[name],name,r["total"],round(m[RATE]["mean"],6),round(100*r["rate_reduction"],4),
                            *[round(x,6) for x in m[RATE]["ci95"]],
                            *[round(m[k]["mean"]*100,5) for k in ("current_high_matching_rate","unprotected_matching_rate","admission_rate")],
                            *[round(m[k]["mean"],6) for k in ("ordinary_mean_wait_h","weighted_wait_h_per_applicant","current_high_move_rate","unprotected_move_rate")],
                            *[people[k] for k in ("between_other_wards","return_moves","later","earlier","lost","gained","more_moves","less_moves","max_delay_h")]])
                if name in ORDER[7:]:
                    fail=[bool(x["arms"][name]["priority"]["tie_difference"]) for x in group]
                    selected=[x["base"] if b else x["arms"][name]["metrics"] for x,b in zip(group,fail)]
                    assert all(y["moves"]<=x["base"]["moves"] for x,y in zip(group,selected))
                    assert sum(x["arms"][name]["moves"] for x in group)==methods[name]["total"]
                    sensitivity[phase][layout][name]=dict(revert_scenes=sum(fail),total=sum(x["moves"] for x in selected),
                            rate_reduction=1-mean(x[RATE] for x in selected)/mean(x["base"][RATE] for x in group))
    with (OUT/"ICU联合调度对比.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.writer(f)
        writer.writerow("阶段 病区容量 场景数 信息范围 规则 代号 换床次数 每百占床患者日换床次数 换床率降幅% 换床率差95%下限 换床率差95%上限 当前高分匹配率% 普通组匹配率% 收治率% 普通申请平均等待小时 加权等待小时每申请 高分组换床率 普通组换床率 非首选区间换床 回首选区换床 延后人次 提前人次 观察期内少收的原申请人次 观察期内新增收治人次 多换床人次 少换床人次 最长新增等待小时".split())
        writer.writerows(out)
    (OUT/"tie_sensitivity.json").write_text(json.dumps(sensitivity,indent=2),encoding="utf8")
    print(len(out),"rows",sensitivity["independent"]["equal"]["first_only"])


if __name__=="__main__":
    main()

