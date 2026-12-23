"""Post-hoc sequential switching experiment. Real future clocks exist only in the simulator."""
from concurrent.futures import ProcessPoolExecutor
from collections import Counter
import sys,json,hashlib
from fair_run import D,OLD,pr,pd,lines
from fair_window import FairPolicy,period,valid
from fair_gate import check_lock

def feed(s,t,prev,ad,arr):
    rows=pr.state_rows(s,t,prev,ad)
    pr.visible_features(rows,s['patients'],pr.DESIGN,ad,prev,t);pr.visible_los(rows,s['patients'])
    arr.append(sum(x['arrival']==t and x['pid'] not in prev for x in rows))
    return rows

def tail(s,snap=None):
    if snap:
        k,L,ad,arr,ledgers=snap;ad=ad.copy();arr=arr.copy();L=L[:k+1]
    else:
        L=[];ad=dict.fromkeys(s['initial'],0);arr=[];ledgers={}
    p=pr.policy_for('pressure0',s)
    for key,v in ledgers.items():setattr(p,key,v.copy() if isinstance(v,Counter) else v)
    for t in range(len(L),60):
        prev={i:b for i,b in (L[-1] if L else s['initial']).items() if t<ad[i]+s['patients'][i]['service_steps']}
        rows=feed(s,t,prev,ad,arr)
        a=p.decide(rows,s['zones'],prev,s['move_budget'],ad,t,arr)
        pr.check_assignment(rows,s['zones'],prev,s['move_budget'],a)
        L.append(a);ad.update({i:t for i in a.keys()-prev.keys()})
    return L
def replay(s,plans):
    prev=s['initial'];ad=dict.fromkeys(prev,0);moves=Counter();debt=Counter();history=[]
    for t,a in enumerate(plans):
        prev={i:b for i,b in prev.items() if t<ad[i]+s['patients'][i]['service_steps']}
        rows=feed(s,t,prev,ad,[])
        history.append(period(rows,s['zones'],prev,a,debt,moves))
        ad.update({i:t for i in a.keys()-prev.keys()});prev=a
    return history
def digest(L):return hashlib.sha256(json.dumps(L,sort_keys=True).encode()).hexdigest()

def run(task):
    raw,control=task
    if 'dev' not in pr.POOLS:pr.POOLS['dev']=pd.loadpool('dev')
    s=pd.scene(raw,pr.POOLS['dev'])
    assert pr.scenario_digest(s)==raw['digest']==control['digest']
    z=s['zones'];M=s['move_budget'];ad=dict.fromkeys(s['initial'],0);arr=[];L=[];events=[]
    p=FairPolicy(pr.ProactiveConfig(300,'placement',0),pr.pressure_for(s,pr.DESIGN),pr.DESIGN,
               pr.ref.MODEL,pr.online.WAIT,s['seed'],s['los_knots'],variant='full')
    prior=tail(s);assert digest(prior)==control['plan_hash']
    before=replay(s,prior)
    for t in range(60):
        prev={i:b for i,b in (L[-1] if L else s['initial']).items() if t<ad[i]+s['patients'][i]['service_steps']}
        rows=feed(s,t,prev,ad,arr)
        a=p.decide(rows,z,prev,M,ad,t,arr)
        L.append(a);ad.update({i:t for i in a.keys()-prev.keys()})
        e=p.decisions[t]
        assert prior[:t]==L[:t]
        if e['kind']=='keep':
            assert a==prior[t];continue
        assert a!=prior[t] and valid(rows,z,prev,prior[t],a)
        snapshot={k:getattr(p,k) for k in ('total_occupied','total_regret','total_low_admitted','total_score_loss',
                  'move_counts','occupancy','match_loss')}
        following=tail(s,(t,L,ad,arr,snapshot));after=replay(s,following)
        diff=lambda end:{k:sum(after[u][k]-before[u][k] for u in range(t,end))
            for k in ('R','back','cross','repeat','Mhigh','Mordinary','D','Dhigh','F','tail','wait')}
        events.append(dict(id=raw['id'],t=t,kind=e['kind'],h=min(59-t,6),prediction6=e['delta'],
                           window=diff(min(t+7,60)),to_end=diff(60)))
        prior=following;before=after
    assert L==prior and digest(L)==raw['plan_hash'] and len(events)==raw['actions']['changed']
    for k,key in [('R','all_moves'),('back','all_return'),('cross','all_lateral'),('repeat','all_repeat'),
                  ('Mhigh','high_moves'),('Mordinary','ordinary_moves'),('D','all_bad'),('Dhigh','high_bad')]:
        assert sum(v['to_end'][k] for v in events)==raw['detail'].get(key,0)-control['detail'].get(key,0)
    return events
if __name__=='__main__':
    check_lock()
    prior={x['id']:x for x in lines(OLD/'dev.jsonl') if x['method']=='pressure0'}
    pilot=sys.argv[1]=='pilot'
    trials=lines(D/('pilot.jsonl' if pilot else 'dev.jsonl'))
    tasks=[(x,prior[x['id']]) for x in trials if x['method']=='full' and x['actions'].get('changed')]
    assert sum(x['method']=='full' for x in trials)==(8 if pilot else 48)
    if pilot:tasks=tasks[:2]
    results=[]
    with ProcessPoolExecutor(int(sys.argv[2]),initializer=pr.init) as ex:
        for i,a in enumerate(ex.map(run,tasks)):
            results.extend(a)
            if i%5==0:print(i+1,len(tasks),len(results),flush=True)
    print('PASS suffix',len(tasks),len(results),flush=True)
    pd.write(D/('pilot_switch.json' if pilot else 'switch.json'),results)
