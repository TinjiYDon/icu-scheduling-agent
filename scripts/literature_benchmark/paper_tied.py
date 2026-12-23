"""Post-lock diagnostics changing only the cost bins and two caps."""
import random,time
from collections import Counter,defaultdict
from paper_data import OUT,write
from waiting_model_test import patient
from dual_waiting import improve,original_improve
from paper_lock import verify
def run():
    verify();tot=defaultdict(Counter)
    for seed in range(36):
        rng=random.Random(7320001+seed)
        zones={i:'ABC'[i%3] for i in range(12)}
        rows={i:patient(i,rng.choice('ABC'),3,0,5+i%2,remaining=2) for i in range(18)}
        prev={i:i for i in range(9)};ref={i:i for i in zones}
        d=sum(zones[g]!=rows[i]['zone'] for i,g in ref.items())
        ranks=rng.sample(range(9),9)
        for label,prices in [('distinct',ranks),('coarse',[x//4 for x in ranks]),('equal',[0]*9),('large',[x*(1<<32) for x in ranks])]:
            for rmax,dmax,b in [(0,d,'both'),(0,12,'moves'),(3,d,'mismatch'),(3,12,'loose')]:
                group=tot[label+'_'+b]
                cost={i:prices[i-9] for i in range(9,18)}
                a=rows,zones,prev,ref,cost,set(cost),3,1,6,dict(A=160,B=100,C=130),True,rmax,dmax
                stats={};events=Counter()
                x=original_improve(*a,stats)
                y=improve(*a,{},terminal=False,counts=events)
                assert y==x,(label,b,seed,stats,events)
                group.update(events);group.update(n=1,separate=int(stats.get('stages',0)==3),strict=int(x!=ref))
    assert sum(x['separate'] for x in tot.values())>0
    write(OUT/'tied.json',tot)
    print(sum(tot.values(),Counter()))
if __name__=='__main__':run()
