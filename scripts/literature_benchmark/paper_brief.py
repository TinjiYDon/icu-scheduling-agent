"""One offline HTML brief built solely from summary counts and aggregate figures."""
from paper_data import OUT,read
from html import escape
from base64 import b64encode
from bs4 import BeautifulSoup
from pathlib import Path
from statistics import mean
import json,sys
def figure(n):
    return "data:image/png;base64,"+b64encode((OUT/n).read_bytes()).decode('ascii')
rate='moves_per_100_patient_days'
wait='weighted_wait_h_per_applicant'
def create():
    main,rep=[read(OUT/(n+'_summary.json'))['all'] for n in ('main','replication')]
    t=read(OUT/'speed_summary.json')
    d=read(OUT/'stochastic_summary.json')
    names={'place300_dyn4':'主模型','risk_face_all':'原风险模型','exact_default':'原单步模型','clinical_locked_48':'临床前瞻','exact_penalty':'高分换床惩罚','score_greedy':'分数贪心','vanc':'Vanc 点预测','hifo':'HIFO 仿射鲁棒','oreilly':'O’Reilly 固定规则','adp':'O’Reilly 近似动态规划','stoch':'两阶段随机对照'}
    def table(tab,tag):
        rows=[]
        for k,name in names.items():
            x=d[tag]['means'] if k=='stoch' else tab['means'][k]
            cells=[f'{x[rate]:.3f}',f'{x[wait]:.3f}',f"{x['matching_rate']*100:.2f}%",f"{x['current_high_matching_rate']*100:.2f}%",f"{x['low_p90_wait_h']:.2f}"]
            rows.append(f'<tr class="{k}"><th scope="row">{name}</th>'+''.join(f'<td>{v}</td>' for v in cells)+'</tr>')
        return '<div class="scroll"><table><thead><tr><th scope="col">策略</th><th>换床率 ↓</th><th>加权等待 ↓</th><th>总匹配 ↑</th><th>高分匹配 ↑</th><th>低分等待 P90 ↓</th></tr></thead><tbody>'+''.join(rows)+'</tbody></table></div>'
    def effect(q):
        v=q['comparisons']['risk_face_all']['metrics'][rate]
        return f"{100*(1-v['estimate']):.2f}%"
    def link(href,title):return '<a href="'+escape(href,quote=True)+'" target="_blank" rel="noopener noreferrer">'+escape(title)+'</a>'
    doc='''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ICU 床位调度综合实验｜结果速览</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6f8;color:#183747;font:16px/1.75 "Microsoft YaHei",system-ui,sans-serif}
main{max-width:1020px;margin:auto;background:white;padding:38px 54px 54px}
h1,h2,h3,p{margin:0 0 .75em}h1{font-size:clamp(26px,4vw,40px);line-height:1.45;margin:.25em 0}h2{font-size:24px;line-height:1.5;padding-top:23px;margin-top:23px;border-top:1px solid #d7e3e9}h3{font-size:17px}
.eyebrow{color:#007469;font-size:14px;font-weight:bold;letter-spacing:.05em}header p{font-size:17px}
section.metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));border-block:1px solid #cfdee4;padding:18px 0;margin:18px 0 22px}
.metrics div+div{border-left:1px solid #cfdee4;padding-left:22px}.metrics strong{display:block;color:#006a61;font-size:32px;line-height:1.4;font-variant-numeric:tabular-nums}
small,.note,footer{color:#4b6473;font-size:14px}img{display:block;width:100%;height:auto;margin:12px auto}
a{color:#056d69;text-underline-offset:3px}table{border-collapse:collapse;min-width:720px;width:100%;font-size:14px;font-variant-numeric:tabular-nums;line-height:1.55}
th,td{text-align:right;white-space:nowrap;padding:7px 9px;border-bottom:1px solid #e0e9ed}th:first-child{text-align:left}thead{background:#183747;color:#fff}tbody th{font-weight:normal}.place300_dyn4,.place300_dyn4 th{background:#e1f4ef;color:#005c52;font-weight:bold}.risk_face_all{background:#edf2f7}.scroll{overflow-x:auto;margin:10px 0 16px}
summary{cursor:pointer;font-size:16px;font-weight:bold;color:#006a61;padding:8px 0}aside{background:#f4f7fa;border-left:4px solid #48708b;padding:16px 20px;margin:16px 0}
footer{margin-top:26px;border-top:1px solid #d7e3e9;padding-top:18px}
@media(max-width:680px){main{padding:20px 16px}.metrics strong{font-size:25px}.metrics div+div{padding-left:8px}.metrics small{font-size:12px}.metrics div{padding-right:6px}h2{font-size:21px}}
@media print{body{background:#fff}main{padding:0}img,.scroll,aside,section.metrics{break-inside:avoid}h2,h3{break-after:avoid}.scroll{overflow:visible}table{min-width:0;font-size:10px}th,td{padding:3px}*{print-color-adjust:exact}}
</style></head><body><main>'''
    doc+=f'''<header><div class="eyebrow">运筹优化研究　/　2,558 份新病例　/　576 个质量场景</div>
<h1>ICU 排床能减少多少换床，代价是什么？</h1>
<p>与原风险模型相比，主模型在两批病例中都减少了高分患者的换床，同时降低了这组患者的病区匹配率。<b>两批都未达到总体换床稳定降低 5% 且等待和匹配全部达标的目标。</b></p></header>
<section class="metrics"><div><small>C16 总换床率降幅</small><strong>{effect(main)}</strong><small>95% 区间含零</small></div>
<div><small>C17 总换床率降幅</small><strong>{effect(rep)}</strong><small>独立重复支持下降</small></div>
<div><small>新版单进程 / 原版速度</small><strong>{t['speed']['single']['ratio']:.2f}×</strong><small>逐期床号完全一致</small></div></section>
<p>每两小时重新排床，先按评分和预算保护收治，再用未来最多三期的到达及离院预测比较候选方案。原风险模型已有临床前瞻，主模型在最后一步加入病区供需压力、分组限制和有限的普通患者替换。</p>
<img alt="主模型相对原风险的换床和匹配变化" src="{figure('primary.png')}">
<aside>当前高分组换床率分别下降 <b>6.33% 和 5.67%</b>，匹配率分别降低 <b>0.465 和 0.616 个百分点</b>。两批匹配率差的区间下端都低于研究容忍界 −0.5 个百分点。低分患者等待 P90 分别增加 0.29 和 0.53 小时。</aside>
<h2>三篇论文在同一 ICU 任务上的对照</h2>
<p class="note">换床率为每百占床日换床次数。加权等待按每位新申请者计，包括截止时尚未入床者。等待单位为小时。低分等待 P90 是每场低分患者中第 90 百分位等待时长的均值。两阶段随机另作敏感性对照。</p>
<h3>C16 主检验　·　1,272 人，192 场</h3>{table(main,'main')}
<details open><summary>C17 独立复核　·　1,286 人，96 场</summary>{table(rep,'replication')}</details>
<p>对比 HIFO 适配，主模型的换床、加权等待和总体匹配均较好。Vanc 和 O’Reilly 的近似动态规划换床更少，但总体匹配较低。固定规则的高分匹配率更高。禁止换床的分数贪心能做到零次换床，因此不能只按这一列评判。</p>
<p class="note">共同约束为容量、禁止驱逐、每人一床、尽量满床和移动上限。各策略保留不同的同分处理和优先级预算。另锁定同一名单、换床与错配上限，192 个共同起点随后 12 小时合计换床为主模型 370、HIFO 371、Vanc 372、严格压力规则 372，差距很小。</p>
<h2>完整多阶段求解速度</h2>
<img alt="原始版本、上一版、新单进程和并行求解的速度对照" src="{figure('speed.png')}">
<p>四版在 8,640 个配对时点的实际分床与账本一致。相对最早程序，单进程节省 47.05% 时间。相对上一版，尚不能确认达到 1.5 倍。精确性针对给定状态的子问题，未来推演只比较有限候选。最慢单期仍需 87.86 秒，不能据此承诺 320 床也能两秒响应。</p>
<h2>证据边界</h2>
<p>MIMIC-IV 3.1 提供真实病例与服务时长。申请、床位与调度过程由模拟产生。高分按三个器官评分分量合计至少 4 定义。病例池之间没有患者重叠，同池患者可以跨场重复。区间按事件种子整簇重采样 20,000 次。结论只适用于所测场景，未经临床部署验证。</p>
<p>Vanc 使用公开分房算例核验，HIFO 使用有限情景仿射鲁棒规划，O’Reilly 的 214 床例日均费用 5.62960，与论文相差约 0.27%。原院数据及部分参数不可得，表中均为统一任务下的适配。两阶段随机对照有 11,398 / 17,280 次只找到可行解，比较受搜索预算限制。</p>'''
    sources=[('https://fspieksma.win.tue.nl/papers/PhDThesis_WimVancroonenburg.pdf#page=45','Vancroonenburg 等的前瞻分房'),('https://optimization-online.org/wp-content/uploads/2021/04/hifo_202301.pdf','HIFO 作者全文'),('https://link.springer.com/article/10.1007/s10479-025-06553-4','O’Reilly 等的近似动态规划')]
    doc+='<footer>模型依据　'+'　·　'.join(link(k,t) for k,t in sources)+'</footer></main></body></html>'
    out=OUT/'ICU综合实验结果速览.html'
    out.write_text(doc,encoding='utf8')
    dom=BeautifulSoup(out.read_bytes(),'html.parser')
    assert len(dom.select('tbody tr'))==22 and len(dom.select('img'))==2
    assert all(i['src'].startswith('data:image/png;base64,') for i in dom.select('img'))
    assert len(dom.select('a'))==3 and not dom.select('script,iframe,link')
    assert '6.145' in dom.text and '6.287' in dom.text and '1.89×' in dom.text
    print(out.name,out.stat().st_size)
if __name__=='__main__':create()
