"""Readable numerical appendix for the locked research round."""
from fair_gate import ps,check_lock
from fair_run import D,pd,pr,ARMS
from care_report import table,effect,LABEL,NAMES
from collections import Counter
import sys
P='pressure0';R=pr.RISK;V=pr.MAIN
names={**NAMES,'full':'完整模型 12h','short':'复核缩至 6h','one_price':'去换床类型计价','no_fair':'去分组移动保护','no_debt':'去历史错配计价','no_return':'禁止交换回归者','joint_route':'上轮联合模型'}
def mean_row(k,d):
    s=d[k];v=s['metrics'];h=s['detail']
    return [names[k],s['moves'],f"{v[ps.RATE]:.4f}",h.get('all_return','—'),h.get('all_lateral','—'),round(v['repeat_moves']*s['n']),
            *[f'{v[q]:.3f}' for q in [ps.WAIT,'low_p90_wait_h']],*[f'{v[q]*100:.3f}' for q in ['matching_rate','current_high_matching_rate','unprotected_matching_rate']],
            *[f'{v[q]:.3f}' for q in ['current_high_move_rate','unprotected_move_rate']]]
def compare(out,d,rows):
    pairs=d['pairs']
    table(out,['候选相对参照','换床率降幅 %','加权等待差 h','高分匹配差 pp','未保护匹配差 pp','未达到的指标'],[
        [names[k]+' 对 '+names[r],*[effect(pairs[k][r],j) for j in (ps.RATE,ps.WAIT,'current_high_matching_rate','unprotected_matching_rate')],
         '、'.join(LABEL[j] for j in pairs[k][r]['failed']) or '均通过'] for k,r in rows])
def create():
    check_lock()
    out=['# 实验统计附表','',
    '每百占床日换床次数、加权等待小时和匹配率先在每个场景内计算，再对场景等权平均。原始次数直接相加。重复移动与回归或横调可重叠。低分 P90 以申请时评分分组，当前高分和未保护组按每期状态分组。表中“未保护”指初始和当前评分都低于 4 者。高分仅为三项 SOFA 分量之和达到 4 的研究分层。','',
    '变化区间使用同一事件种子下的场景配对均值（全样本每簇四场，分负荷每簇两场），按种子簇有放回抽样 20,000 次。括号中是 95% 百分位区间。换床率降幅为正表示少换，等待和匹配用候选减参照，pp 为百分点。门槛表中“均通过”表示总体换床率下降及 16 项保护成立，尚需降幅区间下端达到 5% 才满足最终目标。多次开发、复用病例和事后选择使这些区间只能用于探索。','',
    '每个场景 60 期，每期两小时。三篇论文沿用[上一轮的 ICU 适配](../icu_paper_run/论文综合实验报告.md)。Vancroonenburg 使用点预测，HIFO 为有限情景鲁棒仿射策略，O’Reilly 的 ADP 尚未证实收敛，另列其即时规则。旧模型沿用同一场景的已有结果，逐场核对输入与文件指纹。未对论文方法重新训练或调参。原文目标和成本不同，不据此给原论文排名。']
    for tag,title in [('dev','开发与消融 · 48 场'),('main','C16 已见病例 · 192 场'),('replication','C17 已见病例 · 96 场')]:
        data=pd.read(D/(tag+'.json'));d=data['summary'];pairs=data['pairs'];dev=tag=='dev'
        out+=['','## '+title,'',f'[场景级表格]({tag}_scenes.csv) · [全量区间与审计计数]({tag}.json)']
        order=[R,V,P,'promote','joint_route']+(list(ARMS) if dev else ['full','short','exact_default','vanc','hifo','adp','oreilly'])
        assert set(order)==set(d)
        table(out,['方法','总次数','换床率','回归','横向','重复','加权等待','低分 P90','总匹配 %','高分匹配 %','未保护匹配 %','高分换床率','未保护换床率'],[mean_row(k,d) for k in order])
        rows=[]
        for name in ARMS if dev else ['full','short']:
            a=d[name]['actions'];c=d[name]['direction']
            rows.append([names[name],*[a.get(k,0) for k in ('screened','alternatives','confirmed','changed')],d[name]['touched'],*[c.get(k,0) for k in ('lower','equal','higher')]])
        table(out,['候选','有备选期数','候选个数','进入复核期数','接受期数','有改动场数','少换场数','相同场数','多换场数'],rows)
        out+=['场次方向按每场实际换床次数与基础压力参照比较。横向和回归只分解有可复核记录的模型，缺少分解时记为 —。']
        if dev:
            out+=['','开发准入仅依据事前约定的点值、逐簇剔除和横向次数。下列区间用于描述不确定性。删除分组约束、类型计价或历史费用只修改新层的前瞻比较，候选生成仍可使用已有历史。短窗只缩短第二轮复核。']
            compare(out,data,[(k,P) for k in ARMS]+[('full',R),('full',V),('short','full')])
        else:
            compare(out,data,[(k,r) for k in ('full','short') for r in (P,V,R)]+[('short','full')])
        rows=[]
        for key,label in [('high','高负荷'),('surge','极高负荷')]:
            for ref in [P,R]:
                v=pairs['full'][key+'_'+ref]
                rows.append([label+' 对 '+names[ref],*[effect(v,j) for j in [ps.RATE,ps.WAIT,'low_p90_wait_h','current_high_matching_rate']]])
        table(out,['完整模型分负荷','换床率降幅 %','加权等待差 h','低分 P90 差 h','高分匹配差 pp'],rows)
        rows=[]
        for j in [ps.RATE,*ps.limits]:
            q=ps.limits.get(j)
            threshold='> 0%' if j==ps.RATE else '≥ −5%' if q==1.05 else f'≥ {q*100:g} pp' if q<0 else f'≤ +{q:g} h'
            row=[LABEL[j],threshold]
            for ref in (P,R):
                pair=pairs['full'][ref];row+=[effect(pair,j),'通过' if pair['metrics'][j]['passed'] else '未过']
            rows.append(row)
        table(out,['完整方案','区间界限','对基础压力','判定','对原风险','判定'],rows)
    (D/'02_消融与文献对比.md').write_text('\n'.join(out)+'\n',encoding='utf8')
if __name__=='__main__':create()
