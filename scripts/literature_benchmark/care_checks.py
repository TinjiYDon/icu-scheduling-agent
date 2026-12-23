"""Validate observation boundary, old policy reproduction and saved trial correspondence."""
from copy import deepcopy
from care_run import dispatch,pr,pd,verify,DEST
from care_results import read
from collections import Counter
def check():
    verify();pr.init()
    dev=read('dev');s2=read('second')
    assert len(dev)==480 and len(s2)==336
    seen={(x['id'],x['method']):x for x in dev+s2}
    paired=0
    for row in read('smoke2')+read('pilot'):
        alt=seen[row['id'],'pressure0' if row['method']=='off' else row['method']]
        assert row['digest']==alt['digest'] and row['plan_hash']==alt['plan_hash']
        paired+=1
    check=[]
    for name in ['promote','joint_route']:
        first=max((x for x in seen.values() if x['method']==name),key=lambda x:(x['actions'].get('promote',0),x['actions'].get('redistribute',0),x['id']))
        s=pd.scene(first,pd.loadpool('dev'));r,po=dispatch(name,s)
        cut=53
        alt=deepcopy(s)
        ad=dict.fromkeys(s['initial'],0)
        for step in r['trace'][:cut+1]:
            for p in step['assignment']:ad.setdefault(p,step['t'])
        changed=Counter()
        for i,p in alt['patients'].items():
            if p['arrival']>cut:
                p['arrival']=cut+1 if p['arrival']!=cut+1 else 59;changed['arrival']+=1
            else:
                k=cut-p['arrival']+1
                if len(p['scores'])>k:
                    p['scores'][k:]=[(int(x)+5)%13 for x in p['scores'][k:]];changed['scores']+=1
            if i not in ad or ad[i]+p['service_steps']>cut:
                p['service_steps']+=17;changed['length']+=1
        rr,q=dispatch(name,alt)
        assert all(a['assignment']==b['assignment'] for a,b in zip(r['trace'][:cut+1],rr['trace'][:cut+1]))
        assert po.events[:cut+1]==q.events[:cut+1] and changed['length'] and changed['arrival'] and changed['scores']
        check.append(dict(name=name,scenario=first['id'],identical=cut+1,changed=changed,
                         promotions=sum(e['kind']=='promote' for e in po.events[:cut+1])))
    pd.write(DEST/'checks.json',dict(paired=paired,prefix=check))
    print('PASS',paired,check)
if __name__=='__main__':check()
