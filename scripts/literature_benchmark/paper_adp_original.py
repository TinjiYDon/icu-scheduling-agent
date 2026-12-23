"""Example 2, 214 beds. No ICU data used. Approximate policy iteration, App. A."""
from time import perf_counter
import hashlib
import json
import sys
from pathlib import Path
import numpy as np
from oreilly import CAPACITY,LAMBDA,LOS,LIMITS,PUBLISHED,allocate_counts,_summarize
from paper_adp import OUT,write,evaluate_lstd

RATES=np.asarray(LAMBDA)
MIX=RATES/RATES.sum()
P=np.where(np.eye(5,dtype=bool),1.,.8)/np.asarray(LOS)
TARGET=(5.6449,20.2566,5.9720)
assert sum(CAPACITY)==214


def features(n,q):
    X=np.empty((len(n),15))
    X[:,0:10:2]=n.diagonal(axis1=1,axis2=2)
    X[:,1:10:2]=n.sum(axis=2)-X[:,0:10:2]
    X[:,10:]=q
    return X


def stage(n,q,theta):
    # (36): the expected queue term is common. Matrix of expected continuation
    # and present misplacement cost for each patient in each possible ward.
    w=np.repeat(theta[1:10:2,None],5,axis=1)
    np.fill_diagonal(w,theta[0:10:2])
    w=w*(1-P)+.2*(1-np.eye(5))
    values=[]
    for limit in LIMITS:
        a,m=allocate_counts(n.copy(),q,limit)
        values.append((a,m,a.reshape(len(a),25)@w.ravel()+1.1*m))
    post,moves,best=values[0]
    act=np.zeros(len(n),int)
    for j,(a,m,v) in enumerate(values[1:],1):
        ok=v<best-1.e-11
        best[ok],post[ok],moves[ok],act[ok]=v[ok],a[ok],m[ok],j
    assert (post>=0).all() and (post.sum(axis=2)<=CAPACITY).all()
    assert (post.sum(axis=1)==n.sum(axis=1)+q).all()
    assert (moves<=np.take(LIMITS,act)).all()
    bad=post.sum(axis=(1,2))-post.trace(axis1=1,axis2=2)
    return post,act,moves,bad,.2*bad+1.1*moves


def sample(n,rng):
    arrivals=rng.poisson(RATES.sum(),len(n))
    accepted=np.minimum(arrivals,214-n.sum(axis=(1,2)))
    return rng.multinomial(accepted,MIX),arrivals-accepted


def chain(rng,theta,rep,days,warmup=0,fit=None):
    n=np.zeros((rep,5,5),int)
    q,rejected=sample(n,rng)
    total=np.zeros((rep,5))
    freq=np.zeros(3,int)
    if fit is not None:
        x,nxt=np.empty((days,rep,15)),np.empty((days,rep,15))
        cost=np.empty((days,rep))
    for t in range(-warmup,days):
        post,a,m,bad,c=stage(n,q,theta)
        if t>=0:
            total+=np.column_stack([c,bad,rejected,m,q.sum(axis=1)])
            freq+=np.bincount(a,minlength=3)
            if fit is not None:
                x[t]=features(n,q)
                cost[t]=c
        n=post-rng.binomial(post,P)
        q,rejected=sample(n,rng)
        if t>=0 and fit is not None:
            nxt[t]=features(n,q)
    if fit is not None:
        return evaluate_lstd(x.reshape(-1,15),nxt.reshape(-1,15),cost.ravel(),fit)
    return total/days,(freq/(days*rep)).tolist()


def fixed():
    # Recompute means independently from retained 1,000 per-replicate totals.
    p=OUT.parents[1]/'icu_literature_benchmark/oreilly_original.json'
    d=json.loads(p.read_bytes())
    assert d['days']==1825 and d['repeats']==1000
    assert np.allclose(P,d['departure_probabilities_by_ward_type'])
    assert list(LAMBDA)==d['arrival_rates'] and list(CAPACITY)==d['capacities']
    results=[]
    for x,ref in zip(d['results'],PUBLISHED):
        bad,rej,m,ad,occ=np.array(x['replicate_totals']).T/1825
        assert np.all(occ<=214) and np.all(bad<=occ) and np.all(m<=x['max_transfers'])
        summary={}
        for k,v,y in zip(('cost','nonprimary','redirected'),(.2*bad+1.1*m,bad,rej),ref):
            assert abs(x[k]['mean']-v.mean())<1.e-10 and y==x[k]['published']
            summary[k]=_summarize(v,y)
        results.append(summary)
    return dict(source=p.name,sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                seed=d['seed'],checked_policy_days=d['checked_policy_days'],results=results)


def verify():
    # Direct expected features vs the collapsed per-bed expression, first-day kernels.
    rng=np.random.default_rng(12387)
    n=np.stack([rng.multinomial(c,[.14]*5+[.30],500)[:,:5] for c in CAPACITY],axis=1)
    q,_=sample(n,rng)
    theta=rng.normal(size=15)
    s,act,m,bad,c=stage(n,q,theta)
    raw=[]
    for limit in LIMITS:
        p,r=allocate_counts(n.copy(),q,limit)
        value=.2*(p.sum(axis=(1,2))-p.trace(axis1=1,axis2=2))+1.1*r
        raw.append(value+features(p*(1-P),RATES)@theta)
    error=float(np.max(abs(np.min(raw,axis=0)-(c+features(s*(1-P),RATES)@theta))))
    assert error<1e-9
    n0=np.zeros((100000,5,5),int)
    n0[:,np.arange(5),np.arange(5)]=CAPACITY
    n0[:,4,4]-=10
    n0[:,4,2]=10
    z=rng.binomial(n0,P)
    emp=z.sum(axis=(1,2))
    b=n0[0]
    expected=float((b*P).sum())
    var=float((b*P*(1-P)).sum())
    q,redirected=sample(n0-z,rng)
    offered=q.sum(axis=1)+redirected
    assert np.array_equal(q.sum(axis=1),np.minimum(emp,offered))
    assert abs(emp.mean()-expected)<5*np.sqrt(var/len(emp))
    assert abs(offered.mean()-RATES.sum())<5*np.sqrt(RATES.sum()/len(emp))
    return dict(action_comparisons=len(n),max_value_error=error,transitions=len(emp),
                mean_departures=[expected,float(emp.mean())],var_departures=[var,float(emp.var())],
                mean_arrivals=[float(RATES.sum()),float(offered.mean())],var_arrivals=float(offered.var()),
                mix_expected=MIX.tolist(),mix_simulated=(q.sum(axis=0)/q.sum()).tolist())


def main():
    base=dict(transition_check=verify(),fixed=fixed())
    print('validation',base['transition_check'],flush=True)
    write('original_checks.json',base)
    if '--check' in sys.argv:
        return
    start=perf_counter()
    rng=np.random.default_rng(7307921)
    theta=np.full(15,1.e-4)
    curve=[]
    for n in range(21):
        ev,freq=chain(rng,theta,1000,100,warmup=25)
        gain=float(ev[:,0].mean())
        item=dict(iteration=n,theta=theta.tolist(),mean_cost=gain,frequency=freq)
        curve.append(item)
        print(n,round(gain,5),freq,round(perf_counter()-start,2),flush=True)
        if n<20:
            theta,rank,residual=chain(rng,theta,1000,100,warmup=25,fit=gain)
            item.update(rank=rank,residual=residual)
    write('original_curve.json',dict(seed=7307921,M=100000,N=20,chains=1000,days=100,
          warmup=25,curve=curve,wall_s=perf_counter()-start))
    ev,freq=chain(np.random.default_rng(7307922),theta,1000,1825)
    results={k:_summarize(v,y) for k,v,y in zip(('cost','nonprimary','redirected','transfers','accepted'),
                                                ev.T,TARGET+(None,None))}
    write('original_evaluation.json',dict(seed=7307922,replicates=1000,days=1825,warmup=0,
          frequency=freq,theta=theta.tolist(),results=results,means=ev.tolist(),total_wall_s=perf_counter()-start))
    print(results,flush=True)


if __name__=='__main__':
    main()
