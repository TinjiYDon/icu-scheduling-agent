"""Independent checks before study lock."""
from random import Random
from itertools import permutations,combinations
from unittest.mock import patch
from collections import Counter
import waiting_model_test as tiny
from paper_data import OUT,write,loadpool,scene,DESIGN
from paper_run import init,policy_for,dev,MAIN
from evaluation import state_rows,score_at
from dual_checks import Direct
from clinical_los_policy import visible_los,clinical_paths
from multistage_policy import visible_features
from paper_vanc_window import solve_window as solve_anticipatory
from ablate_dual import check_zero_loss
import run_proactive_refinement as ref
import paper_vanc

def checktiny():
    rng=Random(7320001)
    test=tiny.WaitingTests()
    with patch.object(tiny,'WaitingPolicy',Direct):
        for _ in range(1000):
            b=rng.randint(2,5);g=rng.randint(2,min(b,3));labels='ABC'[:g];zones=dict(enumerate(list(labels)+rng.choices(labels,k=b-g)))
            rows=[tiny.patient(str(i),rng.choice(labels),rng.randrange(6),rng.randrange(-2,4),rng.randrange(10),rng.randrange(6)) for i in range(rng.randint(1,7))]
            n=rng.randint(0,min(b,len(rows)));prev=dict(zip([r['pid'] for r in rows[:n]],rng.sample(list(zones),n)))
            test.check(rows,zones,prev,rng.randint(0,b),1,6)
    return 1000

def vanc_check():
    rng=Random(73501)
    for trial in range(60):
        zones={1:'A',2:'B',3:'B'};prev={'a':1};entered={'a':0}
        rows=[tiny.patient(i,rng.choice('AB'),rng.randrange(4),0) for i in 'abcd']
        p={r['pid']:dict(arrival=0,zone=r['zone'],service_steps=rng.randint(1,4),scores=[r['score']]*7) for r in rows}
        p['e']=dict(arrival=1,zone='B',service_steps=2,scores=[2]*7)
        p['f']=dict(arrival=2,zone='A',service_steps=1,scores=[1]*7)
        w=dict(patients=p,initial=prev,root_tick=0,horizon=3,admitted=entered)
        def visit(t,old,used):
            if t==3:return 0
            live={i:(b,end) for i,(b,end) in old.items() if end>t}
            beds=sorted(set(zones)-{b for b,e in live.values()})
            ids=[i for i in p if p[i]['arrival']<=t and i not in used]
            k=min(len(ids),len(beds));cut=sum(sorted([p[i]['scores'][0] for i in ids if t or i!='a'],reverse=True)[:k-int(t==0)])+(p['a']['scores'][0] if t==0 else 0)
            scores=[]
            for sub in combinations(ids,k):
                if t==0 and 'a' not in sub:continue
                if sum(p[i]['scores'][0] for i in sub)!=cut:continue
                for bed in permutations(beds,k):
                    plan={**live,**{i:(b,t+p[i]['service_steps']) for i,b in zip(sub,bed)}}
                    val=sum((min(3-t,p[i]['service_steps']) if zones[b]!=p[i]['zone'] else 0) for i,b in zip(sub,bed))
                    scores.append(val+(3*(plan['a'][0]!=1) if not t else 0)+visit(t+1,plan,used|set(sub)))
            return min(scores)
        expected=visit(0,{},set())
        a,info=solve_anticipatory(rows,zones,prev,1,[w],tick=0,admitted=entered,move_cost=3,mode='vanc',time_limit=2)
        assert info['optimal'] and info['objective']==expected,(expected,info)
    return 60
def prefix(methods):
    import copy
    s=scene(dev()[1],loadpool('dev'))
    z=s['zones'];M=s['move_budget'];prev=s['initial'];ad={i:0 for i in prev}
    other=copy.deepcopy(s)
    for p in other['patients'].values():
        p['service_steps']+=19;p['scores'][1:]=[10]*(len(p['scores'])-1)
        if p['arrival']>0:p['arrival']=42
    answers=[]
    for sim in [s,other]:
        rows=state_rows(sim,0,prev,ad)
        visible_features(rows,sim['patients'],DESIGN,ad,prev,0);visible_los(rows,sim['patients'])
        arr=[len(rows)-len(prev)]
        draws=clinical_paths(rows,prev,ad,0,arr,3,4,792,ref.MODEL,s['los_knots'],'clinical',beds=len(z))
        result={}
        for method in methods:
            if method==MAIN:a=policy_for(method,sim).decide(rows,z,prev,M,ad,0,arr)
            elif method=='vanc':
                path=paper_vanc.point(rows,z,prev,ad,0,arr,ref.MODEL,s['los_knots'])
                a,inf=solve_anticipatory(rows,z,prev,M,[path],tick=0,admitted=ad,mode='vanc',move_cost=12,time_limit=2)
            else:a,inf=__import__('paper_'+method).decide(rows,z,prev,M,draws,0)
            result[method]=a
        answers.append(result)
    assert answers[0]==answers[1]
    return methods
if __name__=='__main__':
    import sys
    init()
    d=dict(oracle=checktiny(),terminal=check_zero_loss(),vanc=vanc_check(),prefix=prefix([MAIN,'vanc']+sys.argv[1:]))
    print(d,flush=True);write(OUT/'checks.json',d)

