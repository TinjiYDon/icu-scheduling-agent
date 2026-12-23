// Streamlit v2 component. All timeline interaction stays in this session.
export default function ({parentElement, data, setTriggerValue}) {
 const root=parentElement.querySelector('#icu-desk');
 if(!root || !data) return;
 const {book:B,run:R}=data, V1='place300_dyn4', METHODS=B.methods;
 const pages=['调度总览','排床明细','病区预测','模型对比','求解性能'];
 const paths={
  pulse:'M2 12h5l3-8 4 16 3-8h5',grid:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
  bed:'M3 4v16m18 0v-7a3 3 0 0 0-3-3h-6v6M3 16h18 M6 10a2 2 0 1 0 4 0 2 2 0 1 0-4 0',
  chart:'M3 3v18h18 M6 14l5-6 4 4 6-8M17 4h4v4',
  bars:'M4 20v-7h3v7zM11 20V4h3v16zM18 20V9h3v11z',
  gauge:'M3 18a10 10 0 1 1 18 0H3z M12 15l5-6M11 15a1 1 0 1 0 2 0 1 1 0 1 0-2 0',
  back:'M5 12h14M13 6l6 6-6 6',adjust:'M3 7h5m4 0h9M3 17h11m4 0h3M8 7a2 2 0 1 0 4 0 2 2 0 1 0-4 0 M14 17a2 2 0 1 0 4 0 2 2 0 1 0-4 0',
  refresh:'M3 11a9 9 0 1 1 2 7M3 4v7h7',clock:'M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18M12 7v5l3 2',
  high:'M12 3l8 3v6c0 5-8 9-8 9s-8-4-8-9V6z M9 11h6M12 8v6',
  users:'M4 21v-2a5 5 0 0 1 5-5h2a5 5 0 0 1 5 5v2M6 7a4 4 0 1 0 8 0 4 4 0 1 0-8 0M17 4q6 3 0 7M19 15q3 2 2 6',
  target:'M12 2a10 10 0 1 0 0 20 10 10 0 1 0 0-20M12 7a5 5 0 1 0 0 10 5 5 0 1 0 0-10M12 12h.01',
  move:'M3 7h17l-4-4m5 14H4l4 4',prev:'M6 5v14M19 5L8 12l11 7z',next:'M18 5v14M5 5l11 7-11 7z',
  play:'M6 4l13 8-13 8z',pause:'M7 5h3v14H7zM15 5h3v14h-3z',plus:'M5 12h14m-7-7v14',
  exit:'M14 5H5v14h9M10 12h12l-4-4m4 4-4 4',close:'M5 5l14 14M19 5 5 19',
  download:'M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5',info:'M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18M12 11v5M12 8h.01',
  list:'M7 5h14M7 12h14M7 19h14M3 5h.01M3 12h.01M3 19h.01',chev:'M9 6l6 6-6 6',check:'M4 12l5 5L20 6'
 };
 const icon=(id,size=18)=>`<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="${['play','pause'].includes(id)?'currentColor':'none'}"><path d="${paths[id]}"/></svg>`;
 const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
 const n=(x,d=1)=>Number.isFinite(x)?x.toFixed(d):'—', pct=x=>Number.isFinite(x)?n(100*x)+'%':'—';
 const pad=x=>String(x).padStart(2,'0'), timestamp=t=>`第 ${Math.floor(t/12)+1} 天  ${pad(t%12*2)}:00`;
 const sum=xs=>xs.reduce((a,b)=>a+b,0), ids=o=>Object.keys(o);
 const btn=(id,body,cls='',attrs='')=>`<button type="button" data-act="${id}" class="${cls}" ${attrs}>${body}</button>`;
 const opt=(pairs,cur)=>Object.entries(pairs).map(([v,t])=>`<option value="${esc(v)}" ${String(cur)===v?'selected':''}>${esc(t)}</option>`).join('');
 const sel=(id,items,value,label)=>`<select aria-label="${label}" id="${id}">${opt(items,value)}</select>`;
 const tag=(s,c='')=>`<span class="tag ${c}">${s}</span>`, foot=s=>`<div class="note">${icon('info',16)}<span>${s}</span></div>`;
 const pools={main:'C16 主检验',replication:'C17 独立重复'}, loads={high:'高负荷',surge:'极高负荷'};

 const [pool,seed,beds,level]=(R?.scenario||data.default).split('_');
 const zones=R?.zones||{}, wards=[...new Set(Object.values(zones))], frames=R?.frames||[];
 let page=Number.isInteger(data.returnTab)&&pages[data.returnTab]?data.returnTab:0;
 let tick=Number.isInteger(data.returnTick)?Math.min(59,Math.max(0,data.returnTick)):16;
 let selected='', timer=null, delay=1300, filter='all', zone='all', search='', metric='weighted_wait_h_per_applicant';
 let cp=pool,cl='all',cb='0',err=data.error, busy=false, summaryTab='group';
 const history=frames.map((f,t)=>{
    const ps=ids(f.assignment), match=ps.filter(p=>zones[f.assignment[p]]===f.patients[p].zone).length;
    return {used:ps.length, high:ps.filter(p=>f.patients[p].score>=4).length, wait:f.waiting.length,
      match:ps.length?match/ps.length:null,moves:f.moves.length};
 });
 const isHigh=p=>p.score>=4, protectedP=p=>p.initial_score>=4||isHigh(p);
 const prior=t=>t?frames[t-1].assignment:R.initial;
 function spark(k,color){
    const arr=history.slice(Math.max(0,tick-15),tick+1).map(o=>o[k]??0);
    if(arr.length<2)return '';
    const lo=Math.min(...arr),dif=Math.max(...arr)-lo;
    const xy=arr.map((v,i)=>[2+i*92/(arr.length-1),dif?30-25*(v-lo)/dif:19]);
    const line=xy.map(a=>a.join(',')).join(' ');
    return `<svg class="spark" viewBox="0 0 96 37"><defs><linearGradient id="g${k}" x1="0" x2="0" y1="0" y2="1"><stop stop-color="${color}" stop-opacity=".17"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs><polygon points="2,37 ${line} 94,37" fill="url(#g${k})"/><polyline stroke="${color}" fill="none" points="${line}" stroke-width="2" stroke-linejoin="round"/><circle cx="94" cy="${xy.at(-1)[1]}" r="2" fill="${color}"/></svg>`
 }
 function cards(f){
    const h=history[tick], total=sum(history.slice(0,tick+1).map(o=>o.moves));
    const items=[['bed','已占床位','used',h.used,'/ '+R.beds,`占用率 ${pct(h.used/R.beds)}`,'#137b73'],
      ['users','正在候床','wait',h.wait,'人',`本期新增 ${f.arrivals.length} 人`,'#3469c9'],
      ['high','高分在床','high',h.high,'人',`高分候床 ${f.waiting.filter(p=>isHigh(f.patients[p])).length} 人`,'#cd7427'],
      ['target','病区匹配率','match',h.match===null?'—':n(h.match*100),'%',`首选区内 ${Math.round(h.used*h.match)} 人`,'#0f9285'],
      ['move','本期换床','moves',h.moves,'次',`累计 ${total} 次`,'#7659ba']];
    return `<div class="kpis">${items.map(([ico,label,k,val,unit,sub,c])=>`<div class="card kpi" style="--accent:${c}"><div class="cap"><span class="symbol">${icon(ico,17)}</span>${label}</div><div class="value">${val} <small>${unit}</small></div><div class="muted">${sub}</div>${spark(k,c)}</div>`).join('')}</div>`;
 }
 function timeline(){
    return `<section class="card transport"><div class="controls">
     ${btn('prev',icon('prev',17),'square',`aria-label="上一期" ${tick===0?'disabled':''}`)}
     ${btn('play',icon(timer?'pause':'play',18),'primary circle',`title="${timer?'暂停':'播放'}" aria-label="${timer?'暂停':'播放'}"`)}
     ${btn('next',icon('next',17),'square',`aria-label="下一期" ${tick===59?'disabled':''}`)}</div>
     <div id="clockLabel" class="time"><b>${timestamp(tick)}</b><span>第 ${tick+1} / 60 期</span></div>
     <div class="slider"><input type="range" id="tick" aria-label="回放期次" min="0" max="59" value="${tick}" style="--pos:${tick/59*100}%">
     <div class="marks">${[0,12,24,36,48,59].map((t,i)=>btn('at',i===5?'结束':'第 '+(i+1)+' 天','',`data-id="${t}"`)).join('')}</div></div>
     <div class="controls">${sel('rate',{'2600':'0.5×','1300':'1×','650':'2×','325':'4×'},delay,'播放速度')}${btn('reset','回到起点','link')}</div></section>`;
 }
 function wardGrid(f){
    const who=Object.fromEntries(Object.entries(f.assignment).map(([p,b])=>[b,p]));
    const legend=[['same','首选病区'],['other','跨区'],['moved','本期换床'],['empty','空床']];
    return `<article class="card bedcard"><div class="cardhead"><h2>病区床位分布</h2><div class="legend">${legend.map(([c,t])=>`<span><i class="${c}"></i>${t}</span>`).join('')}</div></div>
     <div class="wards">${wards.map(z=>{
        const bb=ids(zones).filter(b=>zones[b]===z);
        return `<div class="ward"><div class="wardname"><b>${z}</b><span>${bb.filter(b=>who[b]).length} / ${bb.length} 床</span></div>
        <div class="beds" style="--cols:${Math.min(8,bb.length)}">${bb.map(b=>{
         const p=who[b], x=f.patients[p], state=!p?'empty':f.moves.includes(p)?'moved':x.zone===z?'same':'other';
         const title=`${z} ${pad(b)} 床 · ${p?p+' / '+x.score+' 分 / 首选 '+x.zone:'空床'}`;
         return btn('bed',`${icon('bed',17)}<span>${pad(b)}</span>${p&&isHigh(x)?'<i class="highdot"></i>':''}`,`bed ${state} ${selected===b?'chosen':''}`,`data-id="${b}" title="${esc(title)}" aria-label="${esc(title)}"`)
        }).join('')}</div></div>`
     }).join('')}</div>
     <div class="cardfoot"><span><i class="highdot"></i> 当前评分 ≥ 4</span><span>选择床位查看分配详情</span></div></article>`
 }
 function details(f){
    const id=ids(f.assignment).find(p=>f.assignment[p]===selected),p=f.patients[id],z=zones[selected],old=prior(tick)[id];
    const head=`<div class="cardhead"><h2>${z} · ${pad(selected)} 床</h2>${btn('closebed',icon('close'),'square','aria-label="关闭床位详情"')}</div>`;
    if(!p)return `<aside class="card">${head}<div class="emptybox">${icon('bed',34)}<h3>本期空床</h3>当前没有患者使用这张床。</div></aside>`;
    const entered=frames.findIndex(x=>x.assignment[id]!=null);
    const status=!old?'本期新收治':old===selected?'留在原床':'从 '+zones[old]+' '+pad(old)+' 床转入';
    const rows=[['当前 / 初始评分',p.score+' / '+p.initial_score],['首选病区',p.zone],['本期决策',status],['截至当前换床',frames.slice(0,tick+1).filter(x=>x.moves.includes(id)).length+' 次'],['入床前等待',R.initial[id]?'初始已在床':(entered-p.arrival)*2+' 小时']];
    return `<aside class="card">${head}<div class="inside"><div class="pid">${id} ${tag(protectedP(p)?'受保护组':'普通组',protectedP(p)?'warm':'')}</div>
      ${rows.map(([l,v])=>`<div class="pair"><span>${l}</span><b>${v}</b></div>`).join('')}
      ${foot((p.zone===z?'当前匹配首选病区。':'当前跨区安置。')+(R.method===V1?'V1 先确定优先参照，再按移动和错配上限调整。':'当前显示所选策略的实际分配。')+'分组只用于仿真。')}</div></aside>`;
 }
 function events(f){
    const a=prior(tick),event=(id,ico,label,body,c)=>`<div class="event"><span class="symbol ${c}">${icon(ico,16)}</span><div><b>${id}</b><span>${body}</span></div><small>${label}</small></div>`;
    const items=[...f.moves.map(id=>event(id,'move','换床',`${zones[a[id]]} ${pad(a[id])} → ${zones[f.assignment[id]]} ${pad(f.assignment[id])}`,'purple')),
      ...f.admissions.map(id=>event(id,'plus','收治',`${zones[f.assignment[id]]} ${pad(f.assignment[id])} 床 · ${f.patients[id].score} 分`,'green')),
      ...f.departures.map(id=>event(id,'exit','离开',`释放 ${zones[a[id]]} ${pad(a[id])} 床`,'slate')),
      ...f.arrivals.filter(id=>f.waiting.includes(id)).map(id=>event(id,'clock','候床',`申请 ${f.patients[id].zone} · ${f.patients[id].score} 分`,'blue'))];
    return `<aside class="card activity"><div class="cardhead"><h2>本期动态</h2>${btn('all','排床明细 '+icon('chev',14),'link')}</div>
     <div class="eventsum">${[['新收治',f.admissions.length],['离开 ICU',f.departures.length],['换床',f.moves.length]].map(([t,v])=>`<div><b>${v}</b>${t}</div>`).join('')}</div>
     <div class="events">${items.join('')||'<div class="emptybox">本期无新增流转</div>'}</div></aside>`;
 }
 function audit(f){
   const s=f.stats,lim=(x,y)=>s[x]==null||s[y]==null?'—':s[x]+' / '+s[y];
   const kv=R.method===V1?[['本期移动 / 上限',f.moves.length+' / '+R.move_budget],['累计额外错配 / 上限',lim('cumulative_regret','cumulative_limit')],['累计分数损失 / 上限',lim('total_score_loss','cumulative_loss_limit')],['候选方案',s.candidates??'—'],['本期决策耗时',n(1000*s.runtime_seconds,1)+' ms']]:
    [['本期移动 / 上限',f.moves.length+' / '+R.move_budget],['本期新收治',f.admissions.length],['本期决策耗时',n(1000*s.runtime_seconds,1)+' ms']];
   if(s.status)kv.push(['求解器状态',esc(s.status)]);
   return `<section class="card audit"><div class="cardhead"><h2>决策核对</h2>${tag(METHODS[R.method])}</div>
      <div class="auditrow">${kv.map(([a,b])=>`<div><span>${a}</span><b>${b}</b></div>`).join('')}</div>
      <div class="help">${R.method===V1?'保护初始或当前评分达到 4 分的患者。累计分数损失上限按普通新收治人数的四分之一向下取整。组别约束只适用于同一状态。':'该对照策略未使用完整的 V1 保护和前瞻机制。'} 耗时来自${R.mode==='archive'?'存档运行':'本次求解'}。</div></section>`;
 }
 function totals(){
    const m=R.metrics;
    const items=[['新收治 / 申请',m.admitted_count+' / '+R.application_count],
      ['期末候床',m.pending_at_end+' 人'],['人均加权等待',n(m.weighted_wait_h_per_applicant,3)+' h'],
      ['病区匹配率',n(m.matching_rate*100,2)+'%'],['累计换床',m.moves+' 次'],
      ['每百占床日换床',n(m.moves_per_100_patient_days,3)+' 次']];
    return `<section class="card audit"><div class="cardhead wrap"><h2>全场结果 · 60 期</h2>${tag(R.mode==='solve'?'本次重算':'存档统计')}</div>
      <div class="auditrow">${items.map(([a,b])=>`<div><span>${a}</span><b>${b}</b></div>`).join('')}</div>
      <div class="help">这里汇总整场 5 天的仿真结果，不随回放期次变化。匹配率按占床时长计算，等待包含期末仍在候床的申请。${R.mode==='solve'?(R.archive_match?' 本次重算与存档的 60 期分床结果逐一相同。':' 本次重算与存档有差异，模型对比页仍使用封存数据。'):''}</div></section>`;
 }
 function patientTable(f){
    const a=prior(tick),ps=ids(f.patients).sort((i,j)=>f.patients[j].score-f.patients[i].score||f.patients[i].arrival-f.patients[j].arrival||i.localeCompare(j));
    const tableRows=ps.map(id=>{
       const p=f.patients[id],b=f.assignment[id],z=zones[b],kind=!b?'waiting':f.moves.includes(id)?'moved':f.admissions.includes(id)?'in':'stay';
       const t=R.initial[id]?null:(b?frames.findIndex(x=>x.assignment[id]!=null):tick+1)-p.arrival;
       return `<tr data-group="${kind}" data-zone="${z||p.zone}" data-id="${id}" data-mismatch="${!!b&&z!==p.zone}" data-severe="${isHigh(p)}"><td><b>${id}</b></td><td>${tag(({waiting:'候床',moved:'换床',in:'新收治',stay:'留床'})[kind],({waiting:'warm',moved:'purple',in:'green',stay:'slate'})[kind])}</td><td>${p.score} / ${p.initial_score}</td><td>${protectedP(p)?'受保护':'普通'}</td><td>${p.zone}</td><td>${b?btn('locate',z+' · '+pad(b)+' 床','link',`data-id="${b}"`):'—'}</td><td>${a[id]?zones[a[id]]+' · '+pad(a[id]):'—'}</td><td>${t===null?'初始在床':2*t+' h'}</td><td>${b?(p.zone===z?'匹配':'跨区'):'—'}</td></tr>`
    }).join('');
    return `<section class="card"><div class="cardhead wrap"><h2>患者清单 <small id="count"></small></h2><div class="filters">
       <input id="search" type="search" placeholder="查找模拟编号" aria-label="查找患者" value="${esc(search)}">
       ${sel('filter',{all:'全部状态',waiting:'候床',in:'新收治',stay:'留床',moved:'换床',severe:'高分患者',mismatch:'跨区'},filter,'状态筛选')}
       ${sel('zone',{all:'全部病区',...Object.fromEntries(wards.map(z=>[z,z]))},zone,'病区筛选')}</div></div>
       <div class="scroll patient-scroll"><table class="patients"><thead><tr>${['模拟编号','决策','当前 / 初始分','分组','首选区','本期床号','上期床号','累计候床','适配'].map(t=>'<th>'+t+'</th>').join('')}</tr></thead><tbody>${tableRows}</tbody></table><div id="noRows" hidden class="emptybox">没有符合筛选条件的患者</div></div>
       <div class="help">候床者按首选病区筛选，等待累计至本期结束。在床者按当前所在区筛选，等待在首次入床时停止。名单按当前评分和申请先后展示。</div></section>${audit(f)}`;
 }

 function forecast(f){
   if(!f.forecast.length)return `<div class="card emptybox">${icon('clock',32)}<h2>本场仿真已结束</h2><p>没有后续期次，可回到前一期检查预测。</p>${btn('prev','返回前一期','outline')}</div>`;
   const qs=z=>f.waiting.filter(p=>f.patients[p].zone===z).length;
   const periods=f.forecast,hours=2*periods.length;
   const pred=(z,k)=>sum(periods.map(d=>d[k][z]||0)), ceiling=Math.max(1,...wards.flatMap(z=>[pred(z,'arrivals'),pred(z,'releases')]));
   const group=(z,k)=>`<div class="hbar"><div><i class="${k}" style="width:${100*pred(z,k)/ceiling}%"></i></div><b>${n(pred(z,k),2)}</b></div>`;
   return `<div class="split forecast"><article class="card">
    <div class="cardhead wrap"><h2>未来 ${hours} 小时病区供需</h2><div class="legend"><span><i class="arrivals"></i>新增申请</span><span><i class="releases"></i>释放床位</span></div></div>
    <div class="wardbars">${wards.map(z=>`<div class="predgroup"><b>${z}</b><div>${group(z,'arrivals')}${group(z,'releases')}</div><span>候床 ${qs(z)} 人</span></div>`).join('')}</div>
    <div class="help">两条柱分别表示预计新增人数和预计释放床数。候床人数按当前首选病区统计，ISO 为模拟病区标签。</div></article>
    <aside class="card"><div class="cardhead"><h2>分期预测</h2>${tag('期望值')}</div>
    <div class="inside">${periods.map(d=>`<div class="period"><b>${timestamp(tick+d.h)}</b><div>预计新增 <strong>${n(sum(Object.values(d.arrivals)),2)}</strong> 人　释放 <strong>${n(sum(Object.values(d.releases)),2)}</strong> 床</div></div>`).join('')}</div></aside></div>
    <section class="card"><div class="cardhead"><h2>各病区的分期明细</h2></div><div class="scroll"><table><thead><tr><th>病区</th><th>当前空床</th>${periods.map(d=>`<th>+${d.h*2} h　新增 / 释放</th>`).join('')}</tr></thead><tbody>${wards.map(z=>`<tr><td>${z}</td><td>${ids(zones).filter(b=>zones[b]===z&&!Object.values(f.assignment).includes(b)).length}</td>${periods.map(d=>`<td>${n(d.arrivals[z],2)} / ${n(d.releases[z],2)}</td>`).join('')}</tr>`).join('')}</tbody></table></div></section>
    ${foot('按本期可见的到达史和训练样本病区占比估计新增申请，按当前在床者的条件释放分布估计空床。各期数字为分期增量，未计未来新收患者的离开。此处是同一预测输入的展示估计，不代表实际发生的事件或求解器抽取的特定情景。')}`;
 }
 const dimensions={
    weighted_wait_h_per_applicant:['加权等待','h/人',false,1,3],
    moves_per_100_patient_days:['换床率','次/百占床日',false,1,3],
    matching_rate:['总体匹配','%',true,100,2],
    current_high_matching_rate:['高分匹配','%',true,100,2],
    current_high_move_rate:['高分换床率','次/百占床日',false,1,3],
    low_p90_wait_h:['初始低分等待 P90','h',false,1,2]
 };
 const pretty=(r,k)=>n(r[k]*dimensions[k][3],dimensions[k][4]);
 function comparison(){
    const current=summaryTab==='case',g=B.groups[cp+':'+cb+':'+cl],vals=current?B.single:g.values;
    if(!vals)return '';
    const [title,unit,up]=dimensions[metric];
    const sorted=ids(vals).sort((a,b)=>(up?-1:1)*(vals[a][metric]-vals[b][metric]));
    const max=Math.max(...sorted.map(k=>vals[k][metric]),0.0001),baseline=vals.exact_default;
    const delta=(k)=>n((vals[V1][k]-baseline[k])*dimensions[k][3],3);
    const options=Object.fromEntries(ids(dimensions).map(k=>[k,dimensions[k][0]]));
    const labels=`<div class="seg">${btn('group','分组汇总',!current?'active':'')}${btn('case','当前场景',current?'active':'')}</div>`;
    const filters=`<div class="filters">${sel('cp',pools,cp,'验证队列')}${sel('cb',{0:'全部床数',40:'40 床',80:'80 床'},cb,'床位规模')}${sel('cl',{all:'两档负荷',...loads},cl,'负荷')}</div>`;
    let ci='';
    if(!current&&cb==='0'&&cl==='all'){
       const c=B.ci[cp],reduction=k=>n((1-vals[V1][k]/vals.risk_face_all[k])*100,2);
       ci=`<article class="card"><div class="cardhead wrap"><h2>相对原风险策略的增量</h2>${tag('配对 95% 区间')}</div><div class="inside ci">
       ${['moves_per_100_patient_days','current_high_move_rate','current_high_matching_rate','low_p90_wait_h'].map((k,i)=>{
        const u=i<2?'%':i===2?' 个百分点':' h';
        return `<div><span>${['总体换床率降幅','高分换床率降幅','高分匹配差','初始低分等待 P90 差'][i]}</span><b>${i<2?reduction(k):n((vals[V1][k]-vals.risk_face_all[k])*(i===2?100:1),3)}${u}</b><small>[${c[k].map(x=>n(x*(i===2?100:1),i<2?2:3)).join(', ')}]</small></div>`
       }).join('')}</div><div class="help">按种子簇重采样 20,000 次。两批均未达到总体换床率稳定降低 5% 且通过全部保护检查的目标。平均等待接近不变时，部分患者的长等待仍可能增加。</div></article>`;
    }
    return `<article class="card"><div class="cardhead wrap">${labels}${current?tag(`${pools[pool]} · ${seed} · ${beds} 床 · ${loads[level]} · 60 期`):filters}</div>
      <div class="comparetitle"><div><h2>${title} <small>${unit} · 越${up?'高':'低'}越好</small></h2><p>${current?'当前场景的十种封存策略':pools[cp]+' · '+g.n+' 个配对场景，逐场等权平均'}</p></div>${sel('metric',options,metric,'比较指标')}</div>
      <div class="rank">${sorted.map(k=>`<div class="hbar ${k===V1?'top':''}"><span>${METHODS[k]}</span><div><i style="width:${vals[k][metric]/max*100}%"></i></div><b>${pretty(vals[k],metric)}</b></div>`).join('')}</div>
      <div class="help">V1 减单步压力策略　加权等待 ${delta('weighted_wait_h_per_applicant')} h/人　换床率 ${delta('moves_per_100_patient_days')} 次/百占床日　匹配率 ${delta('matching_rate')} 个百分点</div></article>
      <article class="card"><div class="cardhead wrap"><h2>同场景指标</h2>${btn('csv',icon('download',16)+'导出 CSV','outline')}</div>
        <div class="scroll"><table class="numbers"><thead><tr><th>策略</th>${Object.values(dimensions).map(d=>`<th>${d[0]}<small>${d[1]} ${d[2]?'↑':'↓'}</small></th>`).join('')}</tr></thead><tbody>${sorted.map(k=>`<tr class="${k===V1?'focus':''}"><td>${METHODS[k]}</td>${ids(dimensions).map(d=>`<td>${pretty(vals[k],d)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>
        <div class="help">高分组按当期评分 ≥ 4 统计。等待 P90 按申请时低分者统计。每人每期加权等待为 2 × (1 + 0.1 × 当前分数) 小时，期末未收治者也计入。</div></article>
      ${ci}${foot('文献对照是 Vancroonenburg 点预测、HIFO 鲁棒规划及 O’Reilly 固定规则和近似动态规划的 ICU 适配。对照的名单限制与 V1 不完全相同。以上均为论文封存结果，现场重算的单场结果只显示在调度工作区。')}`;
 }
 function download(){
    const single=summaryTab==='case', vals=single?B.single:B.groups[cp+':'+cb+':'+cl].values;
    const header=['策略',...Object.values(dimensions).map(d=>d[0]+' ('+d[1]+')')];
    const csv=[header,...ids(vals).map(k=>[METHODS[k],...ids(dimensions).map(d=>pretty(vals[k],d))])].map(r=>r.join(',')).join('\r\n');
    const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\uFEFF'+csv],{type:'text/csv;charset=utf-8'}));
    a.download='ICU_'+(single?(R?.scenario||data.default):cp+'_'+cb+'_'+cl)+'.csv';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),5000);
 }
 function speed(){
    const s=B.speed, labels={original:'原实现 ProactivePolicy',previous:'前版 CertifiedPolicy',single:'V1 单进程 DualPolicy',parallel:'四个预测工作进程'};
    return `<div class="ci speedstats card">${[['单进程相对原实现',n(s.speed.single.ratio,3)+'×'],['单进程相对前版',n(s.versus_previous.ratio,3)+'×'],['并行相对原实现',n(s.speed.parallel.ratio,3)+'×'],['床号核对',s.match?(s.ticks*s.repeats).toLocaleString()+' 点一致':'存在差异']].map(([a,b])=>`<div><span>${a}</span><b>${b}</b></div>`).join('')}</div>
     <article class="card"><div class="cardhead"><h2>同一策略的求解耗时</h2>${tag('160 / 320 床 · 48 场')}</div><div class="rank speedrank">${ids(labels).map(k=>`<div class="hbar ${k==='single'?'top':''}"><span>${labels[k]}</span><div><i style="width:${100*s.times[k]/s.times.original}%"></i></div><b>${n(s.times[k],2)} s</b></div>`).join('')}</div>
     <div class="scroll"><table><thead><tr><th>实现</th><th>相对原实现</th><th>95% 区间</th><th>运行方式</th></tr></thead><tbody>${ids(labels).map(k=>`<tr><td>${labels[k]}</td><td>${n(s.speed[k].ratio,3)}×</td><td>${k==='original'?'基准':s.speed[k].ci.map(x=>n(x,3)).join(' – ')}</td><td>${k==='parallel'?'额外工作进程':'单进程'}</td></tr>`).join('')}</tbody></table></div>
     <div class="help">每场取三次运行的中位耗时，再对 48 场求和。覆盖两种布局、两档床位规模、12 个种子。总计 2,880 个不同场景时点，计入三次重复后共 8,640 个核对点。</div></article>
     ${foot('以上为独立大规模测速的封存结果，不是本次浏览器响应时间。双价格下界与同价检查只在证书充分时提前结束，必要时回退到原精确流程。证明针对给定子问题，不代表多阶段方案全局最优。')}`;
 }

 const by=id=>root.querySelector('#'+id);
 function draw(keepTime=false){
    const f=frames[tick],active=R?.method||V1;
    const nav=pages.map((p,i)=>btn('tab',icon(['grid','list','chart','bars','gauge'][i],17)+p,i===page?'active':'',`data-id="${i}" aria-pressed="${i===page}"`)).join('');
    const head=`<header><div class="shell headin"><div class="brand"><span>${icon('pulse',24)}</span>ICU 调度台</div><nav>${nav}</nav>${btn('legacy','原版工作台'+icon('back',16),'legacy')}</div></header>`;
    const status=R?.mode==='solve'?(R.archive_match?'重算床号一致':'重算与存档有差异'):'存档回放';
    const title=`<div class="pagetop"><div class="pagelabel"><div class="row"><h1>${pages[page]}</h1>${page<3?tag(status,R?.mode==='solve'&&!R.archive_match?'warm':'green'):tag('封存实验')}</div>
     <div class="meta">${page<3?`${METHODS[active]}<i></i>${pools[pool]}<i></i>${beds} 床 · ${loads[level]}<i></i>种子 ${seed}${R?.mode==='solve'?' · 运行 '+n(R.elapsed,1)+' s':''}`:page===3?'同一申请流与容量下的配对比较 · 每场 5 天':'同一 V1 策略下的四种求解实现'}</div></div>
     <div class="controls">${page<4?btn('setup',icon('adjust',17)+'场景设置','outline'):''}${page<3?btn('solve',icon('refresh',17)+'重新求解','primary'):''}</div></div>`;
    const content=!R&&page<3?`<div class="emptybox card">未加载轨迹，可以重试、切换场景或查看封存统计。${btn('setup','选择场景','outline')}</div>`:
       page===0?cards(f)+`<div class="split">${wardGrid(f)}${selected?details(f):events(f)}</div>`+audit(f)+totals():
       page===1?patientTable(f):page===2?forecast(f):page===3?comparison():speed();
    const notice=err?`<div class="warning">${esc(err)} ${R?'已保留上一次成功结果。':''} ${btn('dismiss',icon('close'),'square','aria-label="关闭提示"')}</div>`:'';

    if(keepTime&&by('tick')){
       by('content').innerHTML=content;by('clockLabel').innerHTML=`<b>${timestamp(tick)}</b><span>第 ${tick+1} / 60 期</span>`;
       by('tick').style.setProperty('--pos',tick/59*100+'%');
       root.querySelector('[data-act="prev"]').disabled=tick===0;root.querySelector('[data-act="next"]').disabled=tick===59;
    }else{
      root.innerHTML=`${head}<main class="shell">${title}${notice}${page<3&&R?timeline():''}<div id="content">${content}</div>
      <footer>ICU 床位调度研究　 /　病例驱动仿真　·　仅用于研究演示，不用于临床决策</footer></main><dialog id="panel"></dialog>`;
    }
    if(page===1&&R) filterRows();
 }
 function filterRows(){
    let count=0;
    root.querySelectorAll('.patients tbody tr').forEach(row=>{
       const r=row.dataset;
       row.hidden=!((filter==='all'||filter===r.group||r[filter]==='true')&&(zone==='all'||r.zone===zone)&&r.id.toLowerCase().includes(search.toLowerCase().trim()));
       if(!row.hidden)count++;
    });
    by('count').textContent=count+' 人';by('noRows').hidden=count>0;
 }
 function modal(){
    pause();draw();
    const panel=by('panel');
    panel.innerHTML=`<div class="cardhead"><h2>选择仿真场景</h2>${btn('cancel',icon('close'),'square','aria-label="关闭设置"')}</div>
     <div class="form"><label>验证队列${sel('pool',pools,pool,'验证队列')}</label><label>场景种子<select id="seed" aria-label="场景种子"></select></label>
     <label>床位规模${sel('beds',{40:'40 床',80:'80 床'},beds,'床位规模')}</label><label>目标负荷${sel('level',loads,level,'目标负荷')}</label>
     <label class="wide">调度策略${sel('method',METHODS,R?.method||V1,'调度策略')}</label>
     <p class="wide">每个场景含 60 期，每期 2 小时。读取存档可快速回放。重新求解会在本机运行所选方法，部分大场景可能需要数分钟。运行不会改写论文数据。</p></div>
     <div class="modalactions">${btn('archive','读取存档','outline')}${btn('run',icon('refresh',16)+'重新求解','primary')}</div>`;
    updateSeeds();panel.showModal();
 }
 function updateSeeds(){
    const seeds=B.cases.filter(s=>s.startsWith(by('pool').value+'_')).map(s=>s.split('_')[1]);
    by('seed').innerHTML=opt(Object.fromEntries(seeds.map(s=>[s,s])),seed);
 }
 function send(action,scenario,method){
    if(busy)return;
    pause();busy=true;
    const panel=by('panel');
    if(panel.open)panel.close();
    panel.innerHTML=`<div class="emptybox"><span class="spin">${icon('refresh',28)}</span><h3>${action==='legacy'?'正在进入工程工作台':action==='archive'?'正在核验封存轨迹':'正在本机重新求解'}</h3><span>${action==='legacy'?'CP-SAT / PPO':METHODS[method]+' · 60 期'}</span></div>`;
    panel.oncancel=e=>e.preventDefault();panel.showModal();
    setTriggerValue('task',{action,scenario,method,tab:page>=3?0:page,tick});
 }
 function pause(){clearInterval(timer);timer=null;}
 function play(){
    pause();if(tick>=59)tick=0;
    timer=setInterval(()=>{tick++;if(tick>=59)pause();draw()},delay);
 }
 function click(event){
    const b=event.target.closest('button[data-act]');if(!b||b.disabled||busy)return;
    const a=b.dataset.act,id=b.dataset.id;
    if(a==='setup'){modal();return}
    if(a==='cancel'){by('panel').close();return}
    if(a==='legacy'){send(a);return}
    if(a==='archive'||a==='run'){
       send(a==='run'?'solve':'archive',[by('pool').value,by('seed').value,by('beds').value,by('level').value,'equal'].join('_'),by('method').value);return
    }
    if(a==='solve'){send('solve',R?.scenario||data.default,R?.method||V1);return}
    if(a==='csv'){download();return}
    const wasPlaying=!!timer;pause();
    if(a==='play'&&!wasPlaying)play();
    if(a==='next'||a==='prev'||a==='reset'||a==='at')tick=a==='at'?Number(id):a==='reset'?0:Math.max(0,Math.min(59,tick+(a==='next'?1:-1)));
    if(a==='tab'||a==='all'){page=a==='all'?1:Number(id);selected='';if(a==='all'){filter='all';zone='all';search=''}}
    if(a==='bed'||a==='locate'){selected=a==='bed'&&selected===id?'':id;page=0}
    if(a==='closebed')selected='';
    if(a==='case'||a==='group')summaryTab=a;
    if(a==='dismiss')err=null;
    draw();
 }
 function change(e){
    const id=e.target.id,v=e.target.value;
    if(id==='pool'){updateSeeds();return}
    if(!['rate','filter','zone','cp','cb','cl','metric','tick'].includes(id))return;
    if(id==='rate'){delay=Number(v);if(timer)play();return}
    pause();
    if(id==='filter')filter=v;if(id==='zone')zone=v;
    if(id==='metric')metric=v;if(id==='cp')cp=v;if(id==='cb')cb=v;if(id==='cl')cl=v;
    if(id==='tick')tick=Number(v);
    draw();
 }
 function input(e){
    if(e.target.id==='search'){search=e.target.value;filterRows()}
    if(e.target.id==='tick'){pause();tick=Number(e.target.value);draw(true)}
 }
 root.addEventListener('click',click);root.addEventListener('change',change);root.addEventListener('input',input);
 draw();
 return ()=>{pause();root.removeEventListener('click',click);root.removeEventListener('change',change);root.removeEventListener('input',input)};
}
