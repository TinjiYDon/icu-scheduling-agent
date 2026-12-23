"""Generate an auditable numerical appendix. No model selection by report."""
from care_lock import inspect,DEST,pd
from paper_stats import RATE,WAIT,limits
from paper_run import MAIN,RISK
NAMES={RISK:'原风险',MAIN:'论文 V1','pressure0':'基础压力参照','promote':'仅首次优先','joint_route':'首次优先＋临时病区优化',
       'raw':'直接拦横调','safe':'补换筛查','strict':'排队从严＋筛查','reserve':'短住预留','joined':'三种操作联合',
       'no_history':'联合去历史','route':'仅临时病区优化','no_inflow':'去未来到达','flat_history':'去历史负担',
       'no_recovery':'去接回机会','debt_only':'去队列与到达','neutral':'去保护组额外权重',
       'exact_default':'原单步','hifo':'HIFO 鲁棒适配','adp':'O’Reilly ADP 适配','vanc':'Vancroonenburg 适配','oreilly':'O’Reilly 即时规则'}
LABEL={RATE:'总体换床率降幅',WAIT:'加权等待','high_mean_wait_h':'初始高分平均等待','dynamic_high_wait_h_per_applicant':'当前高分等待负担',
       'p90_wait_h':'等待 P90','low_p90_wait_h':'初始低分等待 P90','admission_rate':'收治率','matching_rate':'整体匹配','high_6h_rate':'初始高分六小时收治'}
for k,v in [('current_high','当前高分'),('current_lower','当前低分'),('protected','保护组'),('unprotected','未保护组')]:
    LABEL[k+'_matching_rate']=v+'匹配'
    LABEL[k+'_move_rate']=v+'换床率降幅'
PCT=lambda k:k in LABEL and k.endswith('_rate') and not k.endswith('_move_rate')
def effect(v,k):
    d=v['metrics'][k]
    if d['unit']=='ratio':
        return f"{100*(1-d['estimate']):+.2f} [{100*(1-d['upper']):+.2f}, {100*(1-d['lower']):+.2f}]"
    r=100 if PCT(k) else 1
    return f"{d['estimate']*r:+.3f} [{d['lower']*r:+.3f}, {d['upper']*r:+.3f}]"
def table(out,head,rows):
    out.extend(['','| '+' | '.join(head)+' |','|---|'+'---:|'*(len(head)-1)])
    out.extend('| '+' | '.join(map(str,r))+' |' for r in rows)
    out.append('')
def vals(x):
    m=x['mean']
    return [x['moves'],f'{m[RATE]:.4f}',f'{m[WAIT]:.4f}',f"{m['low_p90_wait_h']:.3f}",
            *[f'{100*m[k]:.3f}' for k in ('matching_rate','current_high_matching_rate','unprotected_matching_rate')],
            f"{m['current_high_move_rate']:.3f}",f"{m['unprotected_move_rate']:.3f}"]
def build():
    chosen=inspect()['names']
    assert chosen==['promote','joint_route']
    out=['# 全部结果与复核表','',
         '所有新结果来自旧病例回放。场景等权，变化按候选相对参照计算。等待单位为小时，加权等待按申请人归一，P90 先在场内计算。匹配率按占床人期，换床率为每百占床日次数。总次数不按场景归一，不能直接相除替代换床率。初始低分等待与当前低分、未保护组是三个口径。','',
         '## 开发池的 17 组对比','',
         '12 个种子，每个种子含 40、80 床各高、极高负荷，共 48 场。第一轮改变首次分配或拦截动作，第二轮重新排列临时落区。表中动作数依次为优先匹配、短住预留、拦横调、临时区重排发生的期数。各项消融均以对应完整模型为参照。[开发场景明细](development_scenes.csv)']
    head=['策略','换床总数','换床率','加权等待','低分 P90','匹配 %','高分匹配 %','未保护匹配 %','高分换床率','未保护换床率']
    dev=pd.read(DEST/'development.json')['summary'];order=[k for k in NAMES if k in dev]
    assert len(order)==17
    rows=[]
    for key in order:
        x=dev[key];a=x['actions'];d=x['detail']
        rows.append([NAMES[key],*vals(x),d['all_return'],d['all_lateral'],' / '.join(str(a.get(k,0)) for k in ('promote','reserve','bridge','redistribute'))])
    table(out,head+['回归','横向','四种动作'],rows)
    out.extend(['严格筛查与普通预测筛查均没有触发交换，48 场逐床都和基础压力参照相同。直接拦截横向调动共 45 次，41 次突破原有排队时不增加错配的规定，均记录在探索臂中。45 对在下一期合计移动 59 次，22 对至少移动两次。这是当事人的随访计数，净增量应通过完整轨迹的 790 与 761 次比较。','',
         '## 历史回放','',
         'C16 有 48 个种子簇、192 场，C17 有 24 个种子簇、96 场。主要参照为原风险。分组和门槛沿用原协议，按相同种子内的四个场景先取均值，配对重抽样 20,000 次，给出双侧 95% 百分位区间。每个池分别报告，不合并挑选子组。多次选模、病例重复抽取、已经读过两个池的结果都使这些区间只能作为探索性证据。','',
         '三篇文献的 ICU 适配均复用[上一轮实验与复现说明](../icu_paper_run/论文综合实验报告.md)的同场景结果，并核对场景摘要和轨迹文件。HIFO 使用有限情景仿射规则，O’Reilly 的 ADP 尚未证实收敛，Vancroonenburg 的 ICU 适配使用点预测。即时规则与 ADP 分列。各自目标和换床代价不同，不能凭单项指标给原论文排序。'])
    for tag in ('C16','C17'):
        data=pd.read(DEST/(tag+'.json'));summ=data['summary'];pairs=data['pairs']
        out.extend(['',f'### {tag} 分组与模型',f'[场景表]({tag}_scenes.csv) · [效应及区间]({tag}.json)'])
        ordered=[RISK,MAIN,'pressure0',*chosen,'exact_default','vanc','hifo','adp','oreilly']
        assert set(ordered)==set(summ)
        table(out,head,[[NAMES[k],*vals(summ[k])] for k in ordered])
        out.extend(['每次换床按移动前后是否在首选病区分类。回归指从非首选转到首选，横向指在两个非首选之间移动。重复是同人第二次及以后换床，和前两类存在交集。高分错配人期乘二即人时。'])
        rows=[]
        for k in ordered[:5]:
            d=summ[k]['detail'];assert d['all_moves']==d['all_return']+d['all_lateral']
            rows.append([NAMES[k],*[d.get(n,0) for n in ['all_return','all_lateral','all_repeat','high_moves','high_return','high_lateral','low_moves','high_bad','high_bad_after12h','high_bad_first']]])
        table(out,['策略','回归','横向','重复','高分移动','高分回归','高分横向','低分移动','高分错配人期','此前累计错配≥6期且当期高分错配人期','高分首次错配'],rows)
        out.append('重排只在尚有未来一步可预测的前 59 期检查。仅首次优先臂没有运行重排枚举。')
        rows=[]
        for k in chosen:
            a=summ[k]['actions']
            assert not a.get('queue_exceptions',0)
            rows.append([NAMES[k],*['未评估' if k=='promote' and j in ('two_or_more','distinct','feasible') else a.get(j,0) for j in ['promote','two_or_more','distinct','feasible','redistribute','rerouted','queue_exceptions']]])
        table(out,['动作','优先次数','可调≥2期数','涉多个区期数','有其他分配期数','实际重排期数','重排人次','队列例外'],rows)
        out.extend(['总体与分组换床降幅以百分比表示，正数表示少换。匹配与收治变化用百分点，等待变化用小时。括号区间已转换成与点估计相同的单位。表中“全部通过”表示支持总体换床率下降且 16 项保护通过，稳定降低至少 5% 的目标另判，本轮尚无候选达到。'])
        short=[]
        for k in chosen:
            for j in [RISK,MAIN,'pressure0']+(['promote'] if k=='joint_route' else []):
                v=pairs[k][j]
                short.append([NAMES[k]+' 对 '+NAMES[j],*[effect(v,m) for m in (RATE,WAIT,'current_high_matching_rate','unprotected_matching_rate')],
                              '、'.join(LABEL[b] for b in v['failed']) or '全部通过'])
        table(out,['比较','换床降幅 %','加权等待差','高分匹配差','未保护匹配差','未过门槛'],short)
        rows=[]
        for k in chosen:
            for load in ('high','surge'):
                v=pairs[k][load]
                rows.append([NAMES[k]+(' · 高' if load=='high' else ' · 极高'),*[effect(v,m) for m in (RATE,WAIT,'current_high_matching_rate','low_p90_wait_h')]])
        table(out,['相对原风险分负荷','换床降幅 %','加权等待差','高分匹配差','初始低分 P90 差'],rows)
        out.append('以下为原风险对照的全套门槛。总体换床需区间下界大于零，稳定降低至少 5% 还要求下界达到 5% 且 16 项保护全部通过。通过非劣界限只表示区间未超过预设容忍幅度。')
        rows=[]
        for m in [RATE,*limits]:
            guard='> 0%' if m==RATE else '≥ −5%' if limits[m]==1.05 else f'≥ {100*limits[m]:g} 个百分点' if PCT(m) else f'≤ +{limits[m]:g} h'
            row=[LABEL[m],guard]
            for k in chosen:
                v=pairs[k][RISK]
                assert v['metrics'][m]['missing']==0
                row.extend([effect(v,m),'通过' if v['metrics'][m]['passed'] else '未过'])
            rows.append(row)
        table(out,['相对原风险','区间要求','仅首次优先','判定','联合方案','判定'],rows)
    (DEST/'02_全部对比与分组.md').write_text('\n'.join(out)+'\n',encoding='utf8')
    print('report generated',len(out))
if __name__=='__main__':build()
