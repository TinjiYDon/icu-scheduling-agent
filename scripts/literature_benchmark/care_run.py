"""Common-event development evaluation. No patient records or trajectories written."""
import sys,time,hashlib,json
from collections import Counter
from concurrent.futures import ProcessPoolExecutor,as_completed
import paper_run as pr
import paper_data as pd
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig
from care_model import CARE,Config
from care_flow import Routed,VARIANTS
from care_diagnosis import DEST,decompose
from paper_lock import verify
ARMS={'off':Config(),'raw':Config(bridge='raw'),'safe':Config(bridge='safe'),'strict':Config(bridge='strict'),
      'promote':Config(promote=True),'reserve':Config(reserve=True),'joined':Config(True,True,'safe'),
      'no_history':Config(True,True,'safe',history=False),'both':Config(True,True)}
def dispatch(name,s):
    args=pr.ProactiveConfig(300,'placement',0),pr.pressure_for(s,pr.DESIGN),pr.DESIGN,pr.ref.MODEL,pr.online.WAIT,s['seed'],s['los_knots']
    po=Routed(*args,route_cfg=VARIANTS[name]) if name in VARIANTS else CARE(*args,care=ARMS[name])
    ad=dict.fromkeys(s['initial'],0);arr=[];log=[]
    def decide(rows,z,prev,M):
        t=len(arr)
        pr.visible_features(rows,s['patients'],pr.DESIGN,ad,prev,t);pr.visible_los(rows,s['patients'])
        arr.append(sum(x['arrival']==t and x['pid'] not in prev for x in rows))
        a=po.decide(rows,z,prev,M,ad,t,arr)
        ad.update({p:t for p in a.keys()-prev.keys()})
        log.append({k:po.last_audit[k] for k in ('regret','raw_loss_score','cumulative_limit','cumulative_regret','total_score_loss','cumulative_loss_limit')})
        return a
    r=pr.simulate(s,decide,s['move_budget'],4)
    assert len(log)==len(po.events)==60 and not r['metrics']['fallback_count']
    for step,g in zip(r['trace'],log):step['solver_stats']=g
    return r,po
def audit(s,plans,po):
    z=s['zones'];patients=s['patients'];M=s['move_budget']
    strict=PressureGuardedPolicy(GuardConfig(regret_bp=100,instant_cap_bp=250),pr.pressure_for(s,pr.DESIGN),'pressure_queue')
    ad=dict.fromkeys(s['initial'],0);last=s['initial'];c=Counter();debts=Counter();moves=Counter()
    for t,a in enumerate(plans):
        ev=po.events[t];kind=ev['kind'];c[kind]+=1
        prev={i:b for i,b in last.items() if t<ad[i]+patients[i]['service_steps']}
        rows=pr.state_rows(s,t,prev,ad);pr.visible_features(rows,patients,pr.DESIGN,ad,prev,t)
        ref=strict(rows,z,prev,M);g=strict.last_audit;new=a.keys()-prev.keys()
        obj=pr.check_assignment(rows,z,prev,M,a)
        scoring=lambda i:pr.score_at(patients[i],t)
        pending={r['pid'] for r in rows if r['pid'] not in prev}
        protected={i for i in pending|prev.keys() if max(patients[i]['scores'][0],scoring(i))>=4}
        assert not (ref.keys()^a.keys())&protected
        extra=int(obj[4]>g['mismatch_upper'])
        assert extra==ev.get('extra',False)
        if extra:
            assert kind=='bridge' and po.care.bridge!='strict' and len(rows)>len(z)
            assert obj[4]<=min(g['locked_mismatch'],g['minimum_mismatch']+1)
        c['queue_exceptions']+=extra
        c['regret']+=max(0,obj[4]-g['minimum_mismatch'])
        strict.total_regret=c['regret']
        assert c['regret']<=g['cumulative_limit']
        loss=(g['priority_optimum']-obj[1])//100
        c['score_loss']+=loss;c['ordinary']+=len(new-protected)
        assert 0<=loss<=1 and c['score_loss']<=c['ordinary']//4
        if any(scoring(i)>=4 for i in pending-new):assert not loss
        for i in pending-new-protected:
            if t-patients[i]['arrival']>=6:assert all(scoring(i)<=scoring(j) for j in new)
        c['unprotected_ticks']+=len(a.keys()-protected);c['lower_ticks']+=sum(scoring(i)<4 for i in a)
        if kind!='none':
            i,j=ev['pair'];bridge=kind=='bridge'
            assert obj[5]==ev['baseR']-bridge and obj[4]==ev['baseD']+bridge
            assert j in new-protected and z[a[j]]!=patients[j]['zone'] and z[a[i]]==patients[j]['zone']
            if not bridge:assert i in new and z[a[i]]==patients[i]['zone']
            if bridge:
                assert i in prev and a[i]==prev[i] and z[a[i]]!=patients[i]['zone']!=ev['other']
                for h in (1,3,6):
                    if t+h>=len(plans):continue
                    c[f'eligible{h}']+=1
                    num=sum(x in plans[u] and x in plans[u-1] and plans[u][x]!=plans[u-1][x]
                            for u in range(t+1,t+h+1) for x in (i,j))
                    c[f'removed{h}']+=num;c[f'double{h}']+=int(num>=2)
        assert c['promote']+c['bridge']<=min(c['unprotected_ticks'],c['lower_ticks'])*po.care.bp//10000
        moves.update(i for i in prev if a[i]!=prev[i])
        debts.update(i for i,b in a.items() if z[b]!=patients[i]['zone'])
        ad.update({i:t for i in new});last=a
    assert moves==po.move_counts and debts==po.debt and c['regret']==po.total_regret
    assert c['bridge']+c['promote']==po.charges['ordinary']==po.charges['lower']
    c.update(po.opportunities)
    return c
def job(task):
    row,name=task
    if row['pool'] not in pr.POOLS:pr.POOLS[row['pool']]=pd.loadpool(row['pool'])
    s=pd.scene(row,pr.POOLS[row['pool']]);dg=pr.scenario_digest(s)
    r,po=dispatch(name,s) if name in ARMS or name in VARIANTS else (pr.trajectory(name,s),None)
    assert dg==pr.scenario_digest(s)
    m=pr.validate(s,r)
    plans=[x['assignment'] for x in r['trace']]
    d=decompose(s,plans);a=audit(s,plans,po) if po else {}
    assert len(plans)==60 and d['all_moves']==m['moves'] and d['high_moves']==m['current_high_moves']
    assert d['all_repeat']==m['repeat_moves'] and 2*d['all_bad']==m['mismatch_patient_h']
    if po:assert m['loss']==a['score_loss']
    h=hashlib.sha256(json.dumps(plans,sort_keys=True).encode()).hexdigest()
    return dict(**row,id=pd.sid(row),method=name,digest=dg,metrics=m,detail=d,actions=a,plan_hash=h)
def run(tag,rows,names,workers):
    verify();DEST.mkdir(exist_ok=True)
    target=DEST/(tag+'.jsonl')
    assert not target.exists(),target
    tasks=[(r,n) for r in rows for n in names]
    start=time.perf_counter();print(tag,len(tasks),flush=True)
    seen={}
    with ProcessPoolExecutor(workers,initializer=pr.init) as ex,target.open('x',encoding='utf8') as f:
        jobs={ex.submit(job,t):t for t in tasks}
        for i,k in enumerate(as_completed(jobs),1):
            try:x=k.result()
            except Exception:
                print('failure',jobs[k],flush=True)
                for j in jobs:j.cancel()
                raise
            f.write(json.dumps(x,default=pd.js,allow_nan=False)+'\n');f.flush()
            key=x['id'];seen.setdefault(key,{})[x['method']]=x
            if i%20==0 or i in (1,len(tasks)):print(i,round(time.perf_counter()-start,2),flush=True)
    for table in seen.values():
        assert len(table)==len(names) and len({x['digest'] for x in table.values()})==1
        if 'off' in names:assert table['off']['plan_hash']==table['pressure0']['plan_hash']
    assert len(seen)==len(rows)
    print('PASS',tag,len(tasks)*60,flush=True)
if __name__=='__main__':
    tag,n=sys.argv[1:3]
    if tag.startswith('smoke'):run(tag,pr.dev()[:4],['off','pressure0','raw','joined'],int(n))
    elif tag=='dev':run(tag,pr.dev(),['pressure0',pr.MAIN,pr.RISK,'raw','safe','strict','promote','reserve','joined','no_history'],int(n))
    else:
        block,start,end=sys.argv[3:6]
        rows=pr.dev() if block=='dev' else [x for x in pd.grid() if x['block']==block]
        run(tag,rows[int(start):int(end)],sys.argv[6:],int(n))
