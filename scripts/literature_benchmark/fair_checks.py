"""Causal prefix and candidate invariants on old development trajectories only."""
from copy import deepcopy
from collections import Counter
import sys
from fair_run import D,OLD,dispatch,pr,pd,lines,inspect
def run(tag):
    inspect();pr.init()
    rows=lines(D/(tag+'.jsonl'));prior={x['id']:x for x in lines(OLD/'dev.jsonl') if x['method']=='pressure0'}
    assert len(rows)==16
    pool=pd.loadpool('dev');a=Counter()
    for x in rows:
        assert prior[x['id']]['digest']==x['digest']
        if x['method']=='disabled':
            assert prior[x['id']]['plan_hash']==x['plan_hash']
        else:a.update(x['actions'])
    assert a['changed'] and a['confirmed']==a['changed']+a['rejected']
    prefix=[]
    for beds in (40,80):
        row=max((x for x in rows if x['method']=='full' and x['beds']==beds),key=lambda x:(x['actions'].get('changed',0),x['id']))
        s=pd.scene(row,pool);r,po=dispatch('full',s)
        cut=51
        sim=deepcopy(s)
        ad=dict.fromkeys(s['initial'],0)
        for v in r['trace'][:cut+1]:
            for i in v['assignment']:ad.setdefault(i,v['t'])
        changed=Counter()
        for i,p in sim['patients'].items():
            if i not in ad or ad[i]+p['service_steps']>cut:
                p['service_steps']+=13;changed['duration']+=1
            if p['arrival']>cut:
                p['arrival']=cut+1 if p['arrival']!=cut+1 else 59
                changed['arrival']+=1
            else:
                k=cut+1-p['arrival']
                if k<len(p['scores']):
                    p['scores'][k:]=[(q+3)%13 for q in p['scores'][k:]]
                    changed['score']+=1
        alt,other=dispatch('full',sim)
        assert all(v['assignment']==w['assignment'] for v,w in zip(r['trace'][:cut+1],alt['trace'][:cut+1]))
        assert po.decisions[:cut+1]==other.decisions[:cut+1]
        assert changed['duration'] and changed['score'] and changed['arrival']
        prefix.append(dict(beds=beds,identical=cut+1,changed=changed,actions=sum(v['kind']!='keep' for v in po.decisions[:cut+1])))
    assert sum(v['actions'] for v in prefix)>0
    pd.write(D/'prefix.json',dict(pilot=tag,counts=a,control_matches=8,prefix=prefix));print('PASS',prefix,flush=True)
if __name__=='__main__':run(sys.argv[1])
