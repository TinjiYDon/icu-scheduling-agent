"""Aggregate-only appendices. Can regenerate from the locked trial outputs."""
from paper_stats import *
from paper_data import *
from collections import Counter
from pathlib import Path
from functools import reduce
import gzip,paper_lock
NAMES=dict(place300_dyn4='主模型',risk_face_all='原风险模型',clinical_locked_48='临床前瞻',exact_default='单步压力',exact_penalty='高分换床惩罚',score_greedy='分数贪心',oreilly='O’Reilly 规则',adp='O’Reilly ADP',vanc='Vanc 点预测',hifo='HIFO 鲁棒',stoch='两阶段随机',fcfs='先到先得',vanc_point12='旧点预测',hifo1='旧两情景',hifo10='鲁棒十路径',short='看 1 期',long='看 6 期',more_paths='8+12 条路径',no_check='无复核',static24='固定初分',release08='预测时长 ×0.8',release12='预测时长 ×1.2',score_los='仅用评分预测',only_paths='只改预测路径',cost_score='只改等待费用',donor_paths='历史供体路径',abl_current='只约束当前组',abl_total='只约束总体',abl_zero='禁止多余错配',abl_open='去排队开关',abl_reverse='拥堵放宽',abl_uncapped='去累计帽诊断',no_future='关闭候选前瞻',pressure0='去目的区压力',abl_fixed='固定普通名单',abl_base='仅基础压力',eps0='费用余量 0',eps100='费用余量 100',pressure='严格压力',ours='主模型锁名单')
def fmt(x,d=3):return '—' if x is None or not np.isfinite(x) else f'{x:.{d}f}'
def cell(v):return str(v).replace('|','／')
def tab(head,rows):
    return '\n'.join('| '+' | '.join(map(cell,x))+' |' for x in [head,['---']*len(head),*list(rows)])+'\n'
def deliver(name,parts):
    (OUT/name).write_text('\n\n'.join(parts)+'\n',encoding='utf8')
def rate_table(arms,first=False):
    head=['策略','场数','换床率','加权等待 h','普通组 P90 h','总匹配 %','当前高分匹配 %','保护组匹配 %','收治 %','高分 6h 收治 %','重复换床总数']
    return tab(head,([NAMES.get(n,n),len(d),fmt(avg(d,RATE)),fmt(avg(d,WAIT)),fmt(avg(d,'low_p90_wait_h')),*(fmt(avg(d,k)*100,2) if avg(d,k)!=None else '—' for k in ['matching_rate','current_high_matching_rate','protected_matching_rate','admission_rate','high_6h_rate']),sum(x['metrics']['repeat_moves'] for x in d.values())] for n,d in arms.items()))
def csvout(name,rows):
    rows=list(rows);keys=list(dict.fromkeys(k for x in rows for k in x))
    with (OUT/name).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=keys);w.writeheader();w.writerows(rows)
def slim(x):
    return {k:x[k] for k in ('block','id','seed','beds','layout','level','method','digest')}|{k:v for k,v in x['metrics'].items() if isinstance(v,(float,int)) or v is None}
def line(q,d=2,scale=1):
    return fmt(scale*q['estimate'],d)+' ['+fmt(scale*q['lower'],d)+', '+fmt(scale*q['upper'],d)+']'
def reduced(q):return f"{100*(1-q['estimate']):.2f}% [{100*(1-q['upper']):.2f}%, {100*(1-q['lower']):.2f}%]"
def compact_report():
    pop=read(OUT/'population.json')
    unit={x['id']:x for x in pop['rows']}
    doc=['# 确认试验与分组明细','所有率先逐场计算，再按场景等权平均。换床率单位为次/百占床日。高分指三项器官评分合计至少 4。保护组包括初始或当前高分者。普通组等待按申请时分组。每个申请人的加权等待保留截至末期仍在排队者。区间为配对种子簇 20,000 次重采样的双侧 95% 区间。未通过门槛仅表示无法确认符合本研究设定的容忍度。']
    doc+=['## 人群与实际负荷',tab(['池','入组','高分','MICU','SICU','CCU','NICU','均分','剩余时长中位 h','均值 h'],([k,d['n'],d['high'],*(d['wards'][g] for g in ('MICU','SICU','CCU','NICU')),fmt(d['score']),fmt(d['residual_quantiles_h'][1],1),fmt(d['mean_h'],1)] for k,d in pop['mix'].items()))]
    lines=[]
    for key in dict.fromkeys((r['block'],r['level']) for r in unit.values()):
        v=[x for x in unit.values() if (x['block'],x['level'])==key]
        lines.append([*key,len(v),*(fmt(z) for z in [np.mean([x['offered'] for x in v]),np.mean([x['3']['ward_mae'] for x in v]),np.mean([x['3']['total_mae'] for x in v])])])
    doc+=[tab(['区块','负荷','场数','实际负荷','分区到达 MAE','总到达 MAE'],lines),'实际负荷为新申请所需全部服务期数除以总床期。MAE 比较接下来 3 期累计申请数和共同到达模型期望，分区按开发池病区比例分摊，含无首选的 ISO 区。它检验需求输入，不能代表每个模型的决策质量。']
    combined=[];gate={};audit_table=[];curves=[]
    for tag,caption in [('main','C16 主检验'),('replication','C17 独立重复'),('load','轻中负荷'),('layout','按需求配置病区')]:
        data=load(tag);arms=group(data);res=read(OUT/(tag+'_summary.json'))
        assert all(x['digest']==unit[x['id']]['digest'] for x in data)
        audit=read(OUT/(tag+'_audit.json'))
        assert len(audit)==len(data) and sum(y['records'] for y in audit)==60*len(data)
        verified={(y['id'],y['method']):y for y in audit}
        for x in data:
            row=slim(x);actual=verified[x['id'],x['method']]
            row['audit_extra_units']=actual['extra_units']
            row['regret']=actual['extra_units'] if x['method'] in BASE else None
            row['protected_divergence_ticks']=actual['protected_divergence_ticks']
            row['mismatch_over_cap']=actual['mismatch_over_cap']
            if x['method']!=MAIN:
                for field in ('candidates','proactive_accepted','validation_checked','validation_rejected'):
                    row[field]=None
            combined.append(row)
        doc+=['## '+caption,rate_table(arms)]
        rows=[]
        for level in dict.fromkeys(['all']+[x['level'] for x in data]):
            q=group([x for x in data if level=='all' or x['level']==level])
            p=pair(q[MAIN],q[RISK]);v=p['metrics'][RATE]
            rows.append([level,fmt(v['ref']),fmt(v['model']),reduced(v),', '.join(p['failed']) or '无'])
            if level=='all':assert p['failed']==res[level]['comparisons'][RISK]['failed']
        doc+=[tab(['组别','风险参照','主模型','换床率降幅及区间','未通过项'],rows)]
        if tag in ('main','replication'):
            pp=res['all']['comparisons'][RISK];rows=[]
            for k,q in pp['metrics'].items():
                pct=k.endswith('_rate') and q['unit']=='diff';scale=100 if pct else 1
                u='率比' if q['unit']=='ratio' else ('百分点' if pct else 'h')
                rows.append([k,fmt(scale*q['ref'],4),fmt(scale*q['model'],4),u,line(q,4,scale),fmt(scale*limits.get(k,1),3),q['missing'],'通过' if q['passed'] else '未通过'])
            doc+=['### 主模型相对原风险模型',tab(['指标','原风险','主模型','比较单位','主/原或主−原及区间','边界','缺失场','判定'],rows)]
            gate[tag]={m:pair(d,arms[RISK]) for m,d in arms.items() if m!=RISK}
            rows=[]
            for m,d in arms.items():
                if m==MAIN:continue
                q=res['all']['comparisons'][m];p=q['metrics'][RATE];g=gate[tag].get(m)
                rows.append([NAMES[m],reduced(p) if p['unit']=='ratio' else '对手为 0',f"{q['holm']:.3g}" if 'holm' in q else '—',fmt(avg(d,WAIT)-avg(arms[RISK],WAIT)),len(set(g['failed'])-{RATE}) if g else '参照',len(set(q['failed'])-{RATE})])
            doc+=['### 与对手的比较',tab(['对手','主模型对其降幅及区间','Holm p','对手−风险等待 h','对手相对风险保护失败数','主模型相对对手保护失败数'],rows),'保护失败数仅统计 16 个结果指标。对手相对风险与主模型相对对手是两个方向。分数贪心不换床，不能计算相对降幅。Holm 列为开封前锁定的 Vanc、HIFO 鲁棒、O’Reilly 规则三项，各池单独计算。ADP 额外报告。']
            for name,g in arms.items():
                subset=[x for x in audit if x['method']==name]
                def total(k):return sum(x.get(k,0) for x in subset)
                def sum_metric(k):return sum(v['metrics'][k] for v in g.values())
                d=res['all']['details'][name]
                assert total('moved_6')==sum_metric('return12_moved') and total('moved_12')==sum_metric('return24_moved')
                audit_table.append([tag,NAMES[name],d['moves'],sum_metric('moved_patients'),sum_metric('repeat_moves'),fmt(d['days'],1),fmt(100*d['moves']/d['days']),fmt(100*avg(g,'admission_matching_rate'),2),sum_metric('mismatch_patient_h'),str(total('moved_6'))+'/'+str(total('follow_6')),str(total('moved_12'))+'/'+str(total('follow_12')),fmt(total('restricted_12h_sum')/total('restricted_12h_n')),total('protected_divergence_ticks'),total('mismatch_over_cap'),total('extra_units'),sum_metric('loss')])
                vals=[]
                for x in g.values():
                    runs=json.loads(gzip.decompress((OUT/'traces'/(x['id']+'_'+name+'.gz')).read_bytes()))
                    vals.extend(r['s'] for r in runs)
                curves.append([tag,NAMES[name],*(fmt(1000*f,2) for f in np.quantile(vals,[.5,.95,.99])),d['status'].get('OPTIMAL','—'),d['status'].get('FEASIBLE','—'),d['inner'],fmt(d['gap'],6)])
    doc+=['## 原始计数与随访',tab(['组','策略','换床','换过人数','再次换床','占床日','合并率','首次匹配 %','错配人时','12h 移动/随访','24h 移动/随访','截断12h等待','保护差异期','超过参照错配帽期','额外错配人期','分数损失'],audit_table),'随访分母为初入床错配且余下观察窗足够的新收治者，出院后按不再移动计。截断等待只取至少可观察 12 小时的申请人。保护差异按当期实际状态与严格参照的高分名单比较。外部法使用影子账本，差异表示项目保护未对齐，不等同于物理违规。人数为各场人次相加。','## 质量试验耗时',tab(['组','策略','P50 ms','P95 ms','P99 ms','证优','可行未证优','内部回退','平均相对差'],curves),'质量组并发执行，耗时仅供诊断。无状态记录的策略不推定为 100% 证优。内层相对差按目标与界的绝对差除以 max(1, |目标|) 算，再对场平均。精确算法加速看单独配对计时。']
    write(OUT/'versus_risk.json',gate)
    csvout('paired_scenarios.csv',combined)
    deliver('01_确认试验与分组.md',doc)
    print(len(combined),'paired results validated',flush=True)
if __name__=='__main__':paper_lock.verify();compact_report()
