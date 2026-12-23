from paper_results import *
from paper_pathcheck import verify_aux
import statistics
def report():
    paper_lock.verify()
    rows=[r for r in grid() if r['block']=='speed']
    cfg=read(OUT/'checks.json')
    paths=[read(OUT/'paths'/(sid(r)+'.json')) for r in rows[:8]]
    gen=[read(OUT/'generic'/(sid(r)+'.json')) for r in rows[:12]]
    flat=sum(gen,[])
    assert all(len({(x['t'],x['kind']) for x in a})==len(a) for a in gen)
    path_count=sum(x['checks']['path_metrics'] for x in paths)
    inter=sum(x['checks']['intermediate_beds'] for x in paths)
    doc=['# 精确子问题与整场求解速度','## 验证范围','小规模以 '+str(cfg['oracle'])+' 个随机实例枚举等待优化，另核对 60 个确定性前瞻实例及 27 个 HIFO 实例。改变未来到达和离院信息，主模型、Vanc、HIFO 与 ADP 的同前缀动作不变。详见[微例](checks.json)和[HIFO 审计](hifo/checks.json)。','前两组速度种子的 8 场中，对照未加速推演重新核对 '+f'{path_count:,}'+' 条候选路径的九项指标和 '+f'{inter:,}'+' 个非末期预测状态的床号。预测末期允许同价异床，要求指标一致。后续真实分床另做三次整场核验。','## 独立的逐患者逐病区 CP-SAT','前三个速度种子 12 场，每 5 期在实际执行路径取一次快照，共 144 个取样点。分别拦截等待改进、末层落区和预测末期首次适用调用。若实际未调用、预测不存在或末期可用余量为零则可能无该类样本。等待为本期首次非末期改进调用，可能来自内部推演。每个对照问题自建模起限 60 秒，字典序逐层证优。']
    lines=[]
    for kind,name in [('wait','等待'),('placement','末层落区'),('leaf','预测末期')]:
        a=[x for x in flat if x['kind']==kind]
        proof=sum(int(x['proved']) for x in a)
        same=sum(int(x.get('different_beds',False)) for x in a)
        unchanged=sum(int(x.get('no_improvement',False)) for x in a)
        lines.append([name,len(a),144-len(a),proof,unchanged,same,fmt(sum(x['structured'] for x in a)),fmt(sum(x['seconds'] for x in a))])
    doc+=[tab(['类型','实际样本','空位','证优或证无改进','证无严格改善','同价不同床','专用合计 s','通用合计 s'],lines),'通用模型相同目标值可能还原到不同的床号。这里检验的是目标和严格改善条件。计时仅用于诊断，不能将子问题时间比当作端到端加速。预测末期通用模型核对前四项目标，九项推演统计由上面的路径实验独立核对。']
    assert all(x['proved'] for x in flat)
    tied=read(OUT/'tied.json');check=sum((Counter(x) for x in tied.values()),Counter())
    assert check['n']==576 and 'OK' in (OUT/'ties.log').read_text(encoding='utf8',errors='replace')
    doc+=['## 同价和两种上限的定向检查','保持每组患者、床位和参考动作相同，交叉改变等待费用的同价程度和两个上限。36 组 × 4 种费用 × 4 种上限，共 576 次，均逐床一致。大整数费用触发 '+str(check['separate'])+' 次分层求解。零移动上限、参考错配上限均用作较紧设置，松弛设置为最多 3 次移动、12 个错配。设置为紧上限并不表示每个最优解都会取等。另见 [11 个回归测试](ties.log)。',tab(['费用和上限','次数','严格改善','同价回原程序','界不足回原程序','分层求解'],([k,x['n'],x.get('strict',0),x.get('tie',0),x.get('bounded',0),x.get('separate',0)] for k,x in sorted(tied.items())))]
    if not (OUT/'cache_summary.json').exists():
        deliver('03_精确求解与速度.md',doc);return
    verify_aux()
    t=read(OUT/'speed_summary.json');fac=read(OUT/'factor_summary.json');cc=read(OUT/'cache_summary.json')
    assert t['n']==48 and fac['n']==12 and t['match'] and fac['match']
    assert len(set(p['id'] for p in t['pairs']))==48
    cpu=Counter();peak=[];max_tick=Counter();startup={};allrows=[];byid={x['id']:x for x in read(OUT/'population.json')['rows']}
    for row in rows:
        key=sid(row)
        for j in range(3):
            a=read(OUT/'speed'/(key+'_'+str(j)+'.json'))
            assert a['digest']==byid[key]['digest']
            assert a['row']==row and len(a['records'])==60 and a['rep']==j
            res=a['resources'];assert len(res['cpu_s'])==5
            for v in a['records']:
                cpu.update(v['parent_cpu'])
                for k,y in v['wall'].items():max_tick[k]=max(max_tick[k],y)
            cpu['parallel']+=sum(res['cpu_s'][1:])
            peak.append(sum(res['peak_working_set_bytes'])/2**20)
            startup.setdefault((a['block'],a['warmup']),a['warmup'])
            allrows.append(dict(id=key,rep=j,seed=row['seed'],beds=row['beds'],layout=row['layout'],**a['times']))
    csvout('speed_pairs.csv',allrows)
    def ratio(z):return f"{z['ratio']:.3f} [{z['ci'][0]:.3f}, {z['ci'][1]:.3f}]"
    def stat(k):
        return [k,fmt(t['times'][k],2),ratio(t['speed'][k]),fmt(statistics.median(p['original']/p[k] for p in t['pairs'])),*(fmt(a,3) for a in t['tail'][k]),fmt(max_tick[k]),fmt(cpu[k],1)]
    doc+=['## 四个求解版本，同场轮换','48 场 × 60 期 × 3 次重复，共 8,640 个成组核对点。四版的实际床号、审计字段、候选统计、个人换床记录和占床、匹配账本一致。比较范围为锁定策略内部子问题及其执行，不能据此证明对所有未来实现的全局最优。','原始 ProactivePolicy、上一版 CertifiedPolicy、单进程 DualPolicy 和四个预测工作进程共用场景。Windows 每个并发场景块绑定 5 个逻辑 CPU，同一场景只有一个计时臂在运行。其他后台计算、同机并发和硬件调度可能影响墙钟。先预热，按场取三次整场中位数，再用各场中位数之和相除。按 12 个种子簇重采样。',tab(['版本','计时和 s','原版/本版 [95%]','场景比中位数','P50 s','P95 s','P99 s','最大单期 s','三轮 CPU s'],[stat(k) for k in ['original','previous','single','parallel']]),'相对上一版的单进程加速为 '+ratio(t['versus_previous'])+'。全部三轮的 CPU 时间为每期主进程计时累加，并行版另加工作进程整场 CPU 增量。进程池预热含开发样本六期四臂，分块中位数 '+fmt(statistics.median(startup.values()),2)+' s，最高 '+fmt(max(startup.values()),2)+' s。每组主进程与四个子进程历史峰值工作集之和最高 '+fmt(max(peak),0)+' MiB，属于上界，未作逐策略内存归因。','[全部三轮配对秒数](speed_pairs.csv) · [单场结果、证书与分位数](speed_summary.json)']
    sub=[]
    for b in (160,320):
        for lay in ('equal','proportional'):
            a=[z for z in t['pairs'] if byid[z['id']]['beds']==b and byid[z['id']]['layout']==lay]
            assert len(a)==12
            sums=[sum(z[k] for z in a) for k in ['original','previous','single','parallel']]
            sub.append([b,lay,*[fmt(s,1) for s in sums],fmt(sums[0]/sums[2])])
    doc+=[tab(['床数','布局','原始 s','前版 s','单进程 s','并行 s','单进程倍数'],sub),'## 证书与末期投影开关','前三个种子、两种床数及两种布局，共 12 场，均重复 3 次。区间只有 3 个重采样簇，仅作探索性说明。',tab(['双价格','末期投影','整场和 s','相对双关倍数'],([p,l,fmt(fac['times'][k],2),ratio(fac['speed'][k])] for k,p,l in [('neither','关','关'),('price','开','关'),('leaf','关','开'),('full','开','开')])),f"另关预测观测和等待解复用后耗时 {cc['uncached']:.2f} s，开启为 {cc['cached']:.2f} s，开启的倍数为 "+ratio(cc)+'。所有开关的实际床号均重新对齐四臂测速。','三轮事件计数按并行实现累加。一次分支可能命中多个计数，不能直接相加为独立样本。',tab(['事件','次数'],sorted(t['events'].items())),'## 技术修正与限制','精确核验首次遇到 320 床等待子问题超过旧 10 秒诊断上限时中止，未把可行解计作最优。随后仅在精确测试进程中对各版统一去掉内部诊断时限，保留同一模型、随机种子、单线程、求解顺序和证明要求。独立通用 CP-SAT 保留 60 秒限制。质量组的 2 秒搜索与端到端截止试验均未使用此补丁。时限拓展记录见 crossretry.log 与正式测速日志。Windows 进程句柄按指针宽度传递，CPU 掩码序列以列表保存。']
    # Descriptive sensitivity only. Keep all 48 prespecified scenarios above.
    interrupted={(7304006,'proportional'),(7304007,'equal'),(7304007,'proportional'),(7304008,'proportional')}
    steady=[z for z in t['pairs'] if not (byid[z['id']]['beds']==160 and (byid[z['id']]['seed'],byid[z['id']]['layout']) in interrupted)]
    assert len(steady)==44
    speed44=sum(z['original'] for z in steady)/sum(z['single'] for z in steady)
    tt=fac['times'];ab=tt['neither']-tt['price']-tt['leaf']+tt['full']
    extra=[['加入双价格证书','投影关闭',tt['neither'],tt['price']],['加入双价格证书','投影开启',tt['leaf'],tt['full']],['加入末期投影','双价格关闭',tt['neither'],tt['leaf']],['加入末期投影','双价格开启',tt['price'],tt['full']]]
    doc+=['## 开关的条件效果与断点核验',tab(['改动','其余条件','改动前 s','改动后 s','耗时减少'],([a,b,fmt(x,2),fmt(y,2),fmt(100*(1-y/x),2)+'%'] for a,b,x,y in extra)),f"两个开关各自独立节省的时间之和，减去两个同时启用所节省的时间，为 {ab:.2f} 秒。差值为正表示两者节省的时间部分重叠。两项开关试验和缓存试验分别在独立批次内计时，各自有 12 个场景，每个场景进程绑定两个逻辑 CPU。不能把不同批次的绝对时间相减归因。",f"在完成 134 轮整场比较后按要求暂停，恢复前核对原记录，仅补跑四个 160 床场景的 10 轮。重新预热，采用相同分块和计时顺序，以上主结果保留全部 144 轮。作为断点敏感性检查，只取完全在暂停前完成的 44 场，按相同中位数求和口径，单进程相对原版加速为 {speed44:.3f} 倍。预热耗时按有正式输出的进程池统计，包括恢复后的两组。"]
    deliver('03_精确求解与速度.md',doc)
if __name__=='__main__':report()
