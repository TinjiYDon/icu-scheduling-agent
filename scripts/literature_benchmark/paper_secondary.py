from paper_results import *
from paper_run import options
import sys
def evidence():
    paper_lock.verify()
    main=load('main')
    ids={sid(r) for r in grid()[:48]}
    base=[x for x in main if x['id'] in ids]
    core=[x for x in base if x['method']==MAIN]
    audited={(x['id'],x['method']):x['extra_units'] for x in read(OUT/'main_audit.json')}
    risk=[x for x in base if x['method']==RISK]
    parts=['# 机制、稳健性与统一时限','以下均为探索性诊断。主场 192 场用全部 48 个事件种子，子集为预设前 12 个种子的 48 场。每场 60 期。表中点估计按场等权，区间按种子成簇，分组和单位同[确认试验](01_确认试验与分组.md)。']
    sel=read(OUT/'selection.json')
    parts+=['## 旧开发池参数曲线',tab(['配置','超界数','标准化超界和','换床率','加权等待 h','总匹配 %','高分匹配 %'],([k,q['rank'][0],fmt(q['rank'][1]),fmt(q['means'][RATE]),fmt(q['means'][WAIT]),fmt(100*q['means']['matching_rate']),fmt(100*q['means']['current_high_matching_rate'])] for k,q in sel['curve'].items())),'Vanc 选 6、HIFO 选 2、拥堵放宽选 0.25 和 0.50。三个系列都没有通过全部开发保护点门槛，按预定顺序先比较超界项数、标准化超额再比较换床。已废弃的两个开发版本不参与选参。']
    for tag,title in [('ablate','主要消融 · 192 场'),('extra','补充对照与敏感性 · 48 场')]:
        if not (OUT/(tag+'_summary.json')).exists():continue
        data=load(tag);cases=group(([x for x in main if x['method'] in (MAIN,RISK)] if tag=='ablate' else core+risk)+data)
        parts+=['## '+title,rate_table(cases)]
        table=[]
        for n,arm in cases.items():
            if n==MAIN:continue
            q=pair(cases[MAIN],arm,match=n not in ['static24','release08','release12'])
            m=q['metrics'][RATE];d=q['metrics'][WAIT]
            def total(k):return sum(x['metrics'].get(k,0) or 0 for x in arm.values())
            def acts(x):return [r['a'] for r in json.loads(gzip.decompress((OUT/'traces'/(x['id']+'_'+x['method']+'.gz')).read_bytes()))]
            changed=switched=0
            for i,x in arm.items():
                for a,b in zip(acts(x),acts(cases[MAIN][i])):
                    changed+=int(a!=b);switched+=int(set(a)!=set(b))
            missing=n in ('fcfs','vanc_point12','hifo1','hifo10','stoch')
            extra=sum(audited[i,n] for i in arm) if n==RISK else ('—' if missing else total('regret'))
            checks=['—','—'] if missing or n==RISK else [total('validation_checked'),total('validation_rejected')]
            table.append([NAMES[n],reduced(m) if m['unit']=='ratio' else '—',line(d,3),changed,switched,*checks,extra,total('inner_fallback')])
        parts+=[tab(['对手','主模型换床降幅及区间','主−对照等待 h','不同分床期','不同在床名单期','复核','否决','额外错配人期','内部回退'],table),'分床差异含早前决策引起的状态变化。原风险额外错配按独立逐期审核重算，未记录的复核和预算项标为 —。static24、release08/12 同时改变输入，比较两策略对同一扰动的响应应看下表。']
    if (OUT/'budget_effect.json').exists():
        beta=read(OUT/'budget_effect.json')['totals']
        parts+=['## 预算规则如何改变可行选择',tab(['取样轨迹','总期数','开关取消后可额外错配总人期','拥堵公式可额外错配总人期','两者上限不同期','实际额外错配人期','累计余额用完期/有正总额期'],([NAMES[k],a['ticks'],a['opened'],a['reverse'],a['changed'],a.get('spent',0),str(a.get('credit_zero',0))+'/'+str(a['limit_positive'])] for k,a in beta.items())),'在每条轨迹的同一实际状态和余额上重算两种上限，再与执行动作比较。上限不同未必改变最优动作。拥堵系数 0.25/0.50 在主模型状态上有 604 期比原开关更紧，30 期更宽。因此不能按名称推断一定放宽。']
    if (OUT/'robust_summary.json').exists():
        rb=read(OUT/'robust_summary.json')
        parts+=['## 双方同扰动 · 48 场',tab(['扰动','风险参照','主模型','换床降幅','加权等待差 h','高分匹配差 pp','普通组 P90 差 h'],([k,fmt(v['metrics'][RATE]['ref']),fmt(v['metrics'][RATE]['model']),reduced(v['metrics'][RATE]),line(v['metrics'][WAIT],3),line(v['metrics']['current_high_matching_rate'],3,100),line(v['metrics']['low_p90_wait_h'],3)] for k,v in rb.items())),'demand08/12 改变新申请强度，static 冻结初分，slow/fast 分别放大或缩小预测时长 20%。duration 在实际换床后人为延长两小时，每人最多 3 次，属于假设压力测试。pp 为百分点。']
        b=read(OUT/'brier.json')
        parts+=['### h24 后离院预测',tab(['池','预测窗','临床 Brier','仅评分 Brier','临床平均预测','实际离院比例'],([k,h,fmt(q['clinical_'+h]['brier'],5),fmt(q['score_'+h]['brier'],5),*(fmt(np.average([u[j] for u in q['clinical_'+h]['calibration']],weights=[u['n'] for u in q['clinical_'+h]['calibration']]),4) for j in ['p','actual'])] for k,q in b.items() for h in ('6h','12h','24h','48h'))),'Brier 为预测概率和离院指示变量之间的均方差，越低越好。每人 h24 时一次，分箱校准见 [brier.json](brier.json)。']
    if (OUT/'roster.json').exists():
        a=read(OUT/'strict.json');assert len(a)==192
        g=group(read(OUT/'roster.json'))
        parts+=['## 共同名单和两项硬上限','在第 6、18、30、42 期取 192 个同状态快照，锁首期身份、换床与错配上限。四种分配的当期换床和错配都逐例相等。随后统一采用同一压力规则跟踪六期，合计为重复窗口描述，不能当独立患者。',tab(['方法','当期不同病区人次','随后换床合计','随后错配人期'],([NAMES[k],*np.sum([x['arms'][k] for x in a],axis=0)] for k in a[0]['arms'])),'另做 48 场独立滚动。每种方法逐期以自己的状态计算严格参照，并锁定当期名单与两帽。首期之后各法所面对的患者可能不同。',rate_table(g)]
        parts+=[tab(['策略','最大发生次数/人','至少换两次人次','与本状态参照分区不同人次','求解状态'],([NAMES[k],max(x['max_moves'] for x in v.values()),sum(int(c) for x in v.values() for j,c in x['personal_histogram'].items() if int(j)>1),sum(x['shift'] for x in v.values()),dict(sum([Counter(x['status']) for x in v.values()],Counter()))] for k,v in g.items()))]
    if (OUT/'limits.jsonl').exists() and len((OUT/'limits.jsonl').read_bytes().splitlines())==192:
        lim=load('limits')+[x for x in base if x['method'] in ['vanc','hifo']]
        arms=group(lim);assert len(arms)==6
        t=[]
        for k,d in sorted(arms.items()):
            assert len(d)==48
            statuses=sum((Counter(z['metrics']['statuses']) for z in d.values()),Counter())
            assert sum(statuses.values())==2880
            t.append([NAMES[k.split(':')[0]],options(k)[-1],fmt(avg(d,RATE)),fmt(avg(d,WAIT)),fmt(100*avg(d,'matching_rate')),statuses['OPTIMAL'],statuses['FEASIBLE'],statuses['UNKNOWN'],sum(x['metrics']['inner_fallback'] for x in d.values()),fmt(avg(d,'mean_gap'),6)])
        parts+=['## CP-SAT 搜索时限 · 48 场',tab(['对手','限时 s','换床率','等待 h','匹配 %','证优','仅可行','未知','内部回退','均相对差'],t),'搜索时间不包含求解前准备。目标差为求解器所优化的合并目标相对差。无可行在手解时采用可行提示，所有期均进入效果表。']
    if (OUT/'deadline_verified.json').exists():
        raw=read(OUT/'deadline_verified.json');arms=group(raw);assert len(raw)==480
        parts+=['## 两秒端到端截止 · 48 场',rate_table(arms)]
        def timed(k,d):
            a=list(d.values());times=[u for x in a for u in x['times']];ret=[u for x in a for u in x['late_compute_s']]
            ok={i:x for i,x in d.items() if not x['late']}
            return [NAMES[k],len(ret),len(ok),fmt(avg(ok,RATE)),fmt(np.quantile(times,.99),4),fmt(max(times),4),fmt(max(ret,default=0),4),sum(x['difference_ticks'] for x in a)]
        parts+=[tab(['策略','超时回退期','整场无回退数','无回退场换床率','响应 P99 s','最大响应 s','最慢迟到计算 s','与主表不同期'],[timed(k,d) for k,d in arms.items()]),'每期从可见输入准备起先求共同安全参照。候选动作迟到即丢弃，并把同一参照作为实际动作。计时包括进程通信，操作系统唤醒会产生少量超时。迟到计算在响应钟外等待完成，不进入下一步策略状态。外部方法的严格参照采用影子账本。已按照落地动作独立重算每期收治、换床、损失和预算。无回退行只作诊断，不排除实际发生回退的场次。']
    if (OUT/'stochastic_summary.json').exists():
        st=read(OUT/'stochastic_summary.json')
        parts+=['## 预案的两阶段随机对照补充','以相同首期、四条临床路径、未来三期、路径内完全追索优化期望费用。移动费为冻结扩展对照的 1。预案两阶段随机模型与原论文仿射鲁棒规划有不同的允许动作和目标。前 48 场已列进扩展组，其余 240 场为开封后补齐，以下替代家族校正只作敏感性分析。',tab(['组','场数','换床率','加权等待 h','匹配 %','主模型相对降幅','替代家族 Holm p','状态','内部回退'],([k,x['count'],fmt(x['means'][RATE]),fmt(x['means'][WAIT]),fmt(100*x['means']['matching_rate']),reduced(x['comparisons']['stoch']['metrics'][RATE]),format(x['comparisons']['stoch']['holm'],'.4g'),x['status'],x['fallback']] for k,x in st.items()))]
    deliver('02_机制与稳健性.md',parts)
    print('supplement verified',len(parts))
if __name__=='__main__':evidence()
