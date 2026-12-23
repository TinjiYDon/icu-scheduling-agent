"""Additional validation only. Does not change original evaluation or ICU weights."""
import json
from time import perf_counter
import numpy as np
from paper_adp import OUT,write,weights,decide
from paper_adp_original import chain,TARGET,_summarize
from paper_adp_small import build,exact


def scales():
    result=[]
    for M,rep,days in [(1000,10,100),(10000,100,100),(1000000,1000,1000)]:
        t=perf_counter()
        seed=7307921+M
        rng=np.random.default_rng(seed)
        theta=np.full(15,1.e-4)
        curve=[]
        for n in range(21):
            ev,freq=chain(rng,theta,rep,days,warmup=25)
            gain=float(ev[:,0].mean())
            item=dict(iteration=n,theta=theta.tolist(),mean_cost=gain,frequency=freq)
            curve.append(item)
            if n<20:
                theta,rank,residual=chain(rng,theta,rep,days,warmup=25,fit=gain)
                item.update(rank=rank,residual=residual)
        print('Example 2',M,gain,round(perf_counter()-t,2),flush=True)
        result.append(dict(seed=seed,M=M,rep=rep,days=days,warmup=25,curve=curve,
                           wall_s=perf_counter()-t))
        write('original_other_scales.json',result)


def warmup():
    theta=np.array(json.loads((OUT/'original_evaluation.json').read_bytes())['theta'])
    ev,freq=chain(np.random.default_rng(7307922),theta,1000,1825,warmup=90)
    d={k:_summarize(v,y) for k,v,y in zip(('cost','nonprimary','redirected'),ev.T,TARGET)}
    print('Initial state check',d,flush=True)
    write('original_warmup.json',dict(seed=7307922,rep=1000,days=1825,warmup=90,
                                    frequency=freq,results=d))


def tiny_scales():
    # Same transition law, identical post-states share their transition maps.
    def path(rng,A,M):
        seq=np.empty(M+1,int)
        seq[0]=rng.integers(22)
        cum=A.cumsum(axis=1)
        cum[:,-1]=1.
        u=rng.random(M)
        unique,labels=np.unique(cum,axis=0,return_inverse=True)
        maps=np.stack([np.searchsorted(row,u,side='right').astype(np.int8) for row in unique])
        trans=maps[labels.flatten()].T
        # Sequential indexing avoids allocating M-by-22 new arrays at each stride.
        for t in range(M):
            seq[t+1]=trans[t,seq[t]]
        return seq
    from paper_adp_small import F,S
    result=[]
    P,C=build(.2,.3)
    opt=exact(P,C)
    for M in [1000,100000,1000000]:
        rng=np.random.default_rng(732156)
        theta=np.full(6,1.e-4)
        curve=[]
        for n in range(31):
            a=(C+(P@F)@theta).argmin(axis=1)
            k=P[S,a]
            code=str(a[10]+1)+str(a[14]+1)
            ev=path(rng,k,M)
            gain=float(C[S,a][ev[:-1]].mean())
            curve.append(dict(iteration=n,theta=theta.tolist(),actions_11_15=code,E=gain,
                              exact_gain=opt['policy_gains'][code]))
            if n<30:
                seq=path(rng,k,M)
                # Sufficient statistics of observed transitions give exactly
                # X.T @ (X-Xnext) and X.T @ (c-gain) with bounded memory.
                pairs=np.bincount(22*seq[:-1]+seq[1:],minlength=22*22).reshape(22,22)
                mass=pairs.sum(axis=1)
                A=(F.T@(F*mass[:,None]-pairs@F))/M
                b=F.T@((C[S,a]-gain)*mass)/M
                theta=np.linalg.lstsq(A,b,rcond=1.e-10)[0]
        print('Example 1',M,curve[-1],flush=True)
        result.append(dict(seed=732156,rates=[.2,.3],M=M,curve=curve))
        write('small_other_scales.json',result)


def check_icu():
    from copy import deepcopy
    from paper_data import loadpool,scene,sha
    from evaluation import simulate,check_assignment,state_rows
    from oreilly import oreilly_policy
    data=loadpool('dev')
    assert sha(OUT.parent/'dev.json')==weights()['training_pool_sha256']
    times=[]
    caps=[]
    differ=[]
    prefix=0
    for seed in range(7289001,7289004):
        for b in [40,80]:
            for level in ['high','surge']:
                s=scene(dict(seed=seed,beds=b,level=level,layout='equal'),data)
                alt=deepcopy(s)
                for p in alt['patients'].values():
                    p['service_steps']+=123
                    if p['arrival']>0:
                        p['arrival']=1
                def first(scen):
                    prev=scen['initial']
                    x=state_rows(scen,0,prev,{p:0 for p in prev})
                    return x,decide(x,scen['zones'],prev,b//10,[],0)
                assert first(s)==first(alt)
                prefix+=1
                def action(rows,z,prev,M):
                    t=perf_counter()
                    a,stats=decide(rows,z,prev,M,[],len(times)%60)
                    times.append((perf_counter()-t)*1.e3)
                    assert (a,stats)==decide(rows[::-1],z,prev,M,[{'ignored':True}],0)
                    assert check_assignment(rows,z,prev,M,a)[5]==stats['moves']
                    assert a==oreilly_policy(rows,z,prev,stats['cap'])
                    caps.append(stats['cap'])
                    differ.append(a!=oreilly_policy(rows,z,prev,0))
                    return a
                r=simulate(s,action,s['move_budget'],4)
                assert not r['metrics']['violations'] and not r['metrics']['fallback_count']
    out=dict(seeds=[7289001,7289002,7289003],profiles=len(data['pool']),scenarios=prefix,
             prefix_equal=prefix,decisions=len(times),differ_from_zero_cap=sum(differ),
             positive_caps=sum(x>0 for x in caps),ms_median_p95_max=np.percentile(times,[50,95,100]).tolist(),
             violations=0,fallback=0,order_invariant=len(times))
    print(out,flush=True)
    write('icu_audit.json',out)


if __name__=='__main__':
    import sys
    for item in sys.argv[1:]:
        {'icu':check_icu,'warmup':warmup,'large':scales,'small':tiny_scales}[item]()
