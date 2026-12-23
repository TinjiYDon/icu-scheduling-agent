"""Replay the accepted decisions only. Assess prediction and continuation separately.
This post-hoc code never proposes an action from realized future outcomes.
"""
from concurrent.futures import ProcessPoolExecutor
from collections import Counter
import sys
from fair_suffix import feed,digest
from fair_run import D,pr,pd,lines
from fair_gate import check_lock
from fair_window import alternatives,root_info,FairPolicy,VARIANTS,rearrange,valid

def recover(task):
    row,record=task
    if 'dev' not in pr.POOLS:pr.POOLS['dev']=pd.loadpool('dev')
    s=pd.scene(row,pr.POOLS['dev']);assert pr.scenario_digest(s)==row['digest']
    z=s['zones'];M=s['move_budget']
    po=pr.policy_for('pressure0',s);ad=dict.fromkeys(s['initial'],0);arr=[];debt=Counter();plans=[]
    events={v['t']:v for v in record}
    assert len(events)==len(record)==row['actions']['changed']
    for t in range(60):
        prev={i:b for i,b in (plans[-1] if plans else s['initial']).items() if t<ad[i]+s['patients'][i]['service_steps']}
        rows=feed(s,t,prev,ad,arr);old=po.move_counts.copy()
        base=po.decide(rows,z,prev,M,ad,t,arr);chosen=base
        if t in events:
            e=events[t];kind=e['kind']
            if kind in ('route','neutral'):
                chosen,_=rearrange(rows,z,prev,base,ad,t,arr,po.forecast,po.design,po.knots,debt,old,VARIANTS[kind])
            else:chosen=dict(alternatives(rows,z,prev,base,debt,old,po.pressure))[kind]
            assert chosen!=base and valid(rows,z,prev,base,chosen)
            # Only an already-fixed pair is evaluated. The continuation observes one period at a time.
            def score(plan):
                return FairPolicy.value(po,(z,M,ad,t,arr),[s],plan,root_info(rows,z,prev,plan,debt,old),e['h'])
            b,v=score(base),score(chosen)
            e['observed_same_policy']={j:v[j]-b[j] for j in e['window']}
        _,debt,actual=root_info(rows,z,prev,chosen,debt,old)
        po.move_counts=actual
        plans.append(chosen);ad.update({i:t for i in chosen.keys()-prev.keys()})
    assert digest(plans)==row['plan_hash']
    return record
def diagnose(workers):
    check_lock();events=pd.read(D/'switch.json')
    tasks=[(x,[e for e in events if e['id']==x['id']]) for x in lines(D/'dev.jsonl')
           if x['method']=='full' and x['actions'].get('changed')]
    with ProcessPoolExecutor(workers,initializer=pr.init) as ex:
        out=sum(ex.map(recover,tasks),[])
    assert len(out)==len(events)
    result={}
    for name in ['all']+sorted({x['kind'] for x in out}):
        group=[e for e in out if name=='all' or e['kind']==name]
        d=dict(events=len(group),truncated=sum(v['h']<6 for v in group))
        for k in ['prediction6','observed_same_policy','window','to_end']:
            x=[v[k].get('R',0) for v in group]
            d[k]=dict(less=sum(v<0 for v in x),same=x.count(0),more=sum(v>0 for v in x),
                      mean=sum(x)/len(x)/(6 if k=='prediction6' else 1))
            if k=='to_end':d[k].update(net=sum(x),back=sum(v[k]['back'] for v in group),cross=sum(v[k]['cross'] for v in group))
        result[name]=d
    print('verified',len(tasks),result['all'],flush=True)
    pd.write(D/'diagnosis.json',dict(summary=result,events=out))
if __name__=='__main__':diagnose(int(sys.argv[1]))
