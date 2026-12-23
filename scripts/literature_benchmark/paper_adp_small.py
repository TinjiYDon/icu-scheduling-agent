"""Rebuild Example 1, including its 22-state exact MDP and sampled API."""
from itertools import product
from math import exp
import numpy as np
from paper_adp import evaluate_lstd,write

STATES = [(0,0,q) for q in [(),(1,),(2,),(1,1),(1,2),(2,2)]]
STATES += [(a,b,q) for a,b in [(1,0),(2,0),(0,1),(0,2)] for q in [(),(1,),(2,)]]
STATES += [(a,b,()) for b in (1,2) for a in (1,2)]
DEPARTURE = [[0.,.2,.25],[0.,.1,1./3.]]
F = np.array([[a==1,a==2,b==1,b==2,q.count(1),q.count(2)] for a,b,q in STATES],float)
S = np.arange(22)


def build(l1,l2):
    P,C = np.zeros((22,2,22)),np.zeros((22,2))
    lam = l1+l2
    u,v = l1/lam,l2/lam
    pm = exp(-lam)
    for s,(a,b,q) in enumerate(STATES):
        for j in (0,1):
            beds=[a,b]
            moves=0
            for i in q:
                k=i-1
                if j and beds[k] not in [0,i] and not beds[1-k]:
                    beds[1-k],beds[k] = beds[k],0
                    moves+=1
                beds[1-k if beds[k] else k]=i
            C[s,j]=len(q)+.2*((beds[0]==2)+(beds[1]==1))+1.1*moves
            for gone in product([0,1],repeat=2):
                prob=1.
                for k,t in enumerate(beds):
                    p=DEPARTURE[k][t]
                    prob*=p if gone[k] else (1-p)
                if not prob:
                    continue
                post=[0 if gone[k] else beds[k] for k in (0,1)]
                free=post.count(0)
                m1=lam*pm if free==2 else 1-pm
                m2=1-pm-m1
                arrivals=[1] if free==0 else [pm,m1*u,m1*v]
                if free==2:
                    arrivals.extend([m2*u*u,2*m2*u*v,m2*v*v])
                for q2,mass in zip([(),(1,),(2,),(1,1),(1,2),(2,2)],arrivals):
                    P[s,j,STATES.index((*post,q2))]+=prob*mass
    assert np.min(P)>=0 and np.allclose(P.sum(axis=2),1)
    assert (np.where(C[:,0]!=C[:,1])[0]+1).tolist()==[11,15]
    return P,C


def exact(P,C):
    pi=np.zeros(22,int)
    hist=[]
    for _ in range(10):
        # Bias at state 1 is zero. Replace its column with the gain.
        A=np.eye(22)-P[S,pi]
        A[:,0]=1
        h=np.linalg.solve(A,C[S,pi])
        gain=float(h[0])
        h[0]=0
        hist.append(gain)
        q=C+P@h
        new=q.argmin(axis=1)
        if np.array_equal(pi,new):
            break
        pi=new
    residual=np.max(abs(q.min(axis=1)-gain-h))
    assert residual<1.e-10
    # Independent enumeration, stationary expected cost of each distinct policy.
    costs={}
    for x,y in product([0,1],repeat=2):
        chosen=np.zeros(22,int)
        chosen[10],chosen[14]=x,y
        K=P[S,chosen].T-np.eye(22)
        K[-1]=1.
        dist=np.linalg.solve(K,np.eye(22)[-1])
        assert dist.min()>-1e-11
        costs[str(x+1)+str(y+1)]=float(dist@C[S,chosen])
    assert abs(min(costs.values())-gain)<1e-10
    return dict(gain=gain,policy=(pi+1).tolist(),policy_gains=costs,bellman_residual=float(residual),history=hist)


def simulate(P,C,theta,rng,M,fit):
    a=(C+(P@F)@theta).argmin(axis=1)
    cdf=P[S,a].cumsum(axis=1)
    cdf[:,-1]=1.
    seq=np.empty(M+1,int)
    seq[0]=int(rng.integers(22))
    # Generate the transition from every possible current state under the
    # same uniform draw. Only one of these transitions is taken each step.
    u=rng.random(M)
    lookup=np.array([np.searchsorted(row,u,side='right') for row in cdf],np.int8)
    for t in range(M):
        seq[t+1]=lookup[seq[t],t]
    c=C[seq[:-1],a[seq[:-1]]]
    if fit is None:
        return float(c.mean()),str(a[10]+1)+str(a[14]+1)
    return evaluate_lstd(F[seq[:-1]],F[seq[1:]],c,fit)[0]


def run(l1,l2,seed=732156,M=10000):
    rng=np.random.default_rng(seed)
    P,C=build(l1,l2)
    opt=exact(P,C)
    theta=np.full(6,1.e-4)
    curve=[]
    for n in range(31):
        ev,actions=simulate(P,C,theta,rng,M,None)
        curve.append(dict(iteration=n,E=ev,theta=theta.tolist(),actions_11_15=actions,
                          exact_gain=opt['policy_gains'][actions]))
        if n<30:
            theta=simulate(P,C,theta,rng,M,ev)
    return dict(rates=[l1,l2],seed=seed,M=M,exact=opt,curve=curve,
                residual_mass=float(abs(P.sum(axis=2)-1).max()),P=P.tolist(),C=C.tolist())


if __name__=='__main__':
    cases=[run(.2,.3),run(.1,.2),run(.3,.2)]
    for case in cases:
        print(case['rates'],case['exact'],case['curve'][-1])
    write('small.json',dict(assumed_rates=True,cases=cases))
