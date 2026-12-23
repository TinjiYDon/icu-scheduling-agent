"""Price overflow slots using a frozen, leave-the-flexible-group-out market.
Only conditional destination optimality is claimed. No clinical outcomes enter.
"""
from collections import Counter
from dataclasses import dataclass
import numpy as np
from scipy.optimize import linear_sum_assignment
from clinical_los_policy import conditional_release
from multistage_forecast_v2 import arrival_mean
from exact import _assign_beds
from care_model import CARE,Config

@dataclass(frozen=True)
class RouteConfig:
    promote:bool=False
    history:bool=True
    forecast:bool=True
    recovery:bool=True
    protected:bool=True
    debt_only:bool=False

VARIANTS={'route':RouteConfig(),'joint_route':RouteConfig(promote=True),
          'flat_history':RouteConfig(history=False),'no_inflow':RouteConfig(forecast=False),
          'no_recovery':RouteConfig(recovery=False),'neutral':RouteConfig(protected=False),
          'debt_only':RouteConfig(debt_only=True)}

def price(stays,pressures,blocked_returns,weight):
    return round(1_000_000*weight*sum(s*p*(1-q) for s,p,q in zip(stays,pressures,blocked_returns,strict=True)))

def market(returns,applicants,free):
    """Bounded congestion and release opportunity indices, not calibrated probabilities."""
    demand=returns+applicants
    return demand/(1+free+demand),min(1.,free/(1+demand))

def route(start,old,pref,price_map):
    ids=sorted(start);slots=sorted(start.values());n=len(ids)
    def solve(mat):
        rr,cc=linear_sum_assignment(mat)
        assert len(rr)==n and np.isfinite(mat[rr,cc]).all()
        return {ids[i]:slots[j] for i,j in zip(rr,cc)}
    allowed=np.array([[g not in (pref[i],old.get(i)) for g in slots] for i in ids])
    keep=np.array([[int(g==start[i]) for g in slots] for i in ids])
    # A second assignment that minimizes unchanged slots detects real choices,
    # including longer cycles, ignoring swaps of identical slot labels.
    alternate=solve(np.where(allowed,keep,np.inf))
    value=lambda z:sum(price_map[i,g] for i,g in z.items())
    if alternate==start:return start,dict(feasible=0,saved=0)
    cost=np.array([[price_map[i,g]*(n+1)+int(g!=start[i]) for g in slots] for i in ids],dtype=np.int64)
    assert int(cost.max())*n<2**52
    z=solve(np.where(allowed,cost,np.inf))
    gain=value(start)-value(z)
    assert gain>=0 and (gain>0 or z==start) and Counter(z.values())==Counter(slots)
    return z,dict(feasible=1,saved=gain,redistribute=int(gain>0),rerouted=sum(z[i]!=start[i] for i in start))

def rearrange(rows,z,prev,base,ad,t,arrivals,forecast,design,knots,debt,moves,cfg):
    horizons=[h for h in (1,3,6) if t+h<60]
    if not horizons:return base,{}
    by={r['pid']:r for r in rows}
    ward={i:z[b] for i,b in base.items()};old={i:z[b] for i,b in prev.items()}
    pref={i:r['zone'] for i,r in by.items()}
    flex={i:g for i,g in ward.items() if g!=pref[i] and old.get(i)!=g}
    if len(flex)<2:return base,{}
    if len(set(flex.values()))<2:return base,{'two_or_more':1}
    prot={i for i in base if max(by[i]['score'],by[i]['initial_score'])>=4}
    count=design['development_zone_counts'];capacity=Counter(z.values());slots=Counter(flex.values())
    wait=Counter(pref[i] for i in sorted(by.keys()-base.keys()))
    ids=sorted(base);G=sorted(capacity)
    S={i:1-conditional_release(knots,by[i]['clinical_cdf'],t-ad[i] if i in prev else 0,horizons) for i in ids}
    def need_factor(i):
        return 1+int(i in prot and cfg.protected)*.5+(min(6,debt[i])/6 if cfg.history else 0)
    def weight(i):
        return need_factor(i)+(min(moves[i]+int(i in prev),3)/3 if cfg.history else 0)
    pressure={g:[] for g in G};recovery={i:[] for i in flex}
    for k,h in enumerate(horizons):
        avg=sum(S[i][k] for i in sorted(flex))/len(flex)
        fixed=Counter();returns=Counter()
        for i in ids:
            if i not in flex:fixed[ward[i]]+=S[i][k]
            if ward[i]!=pref[i]:returns[pref[i]]+=S[i][k]*need_factor(i)
        free={g:max(0.,capacity[g]-fixed[g]-slots[g]*avg) for g in G}
        inflow=arrival_mean(arrivals,len(z),h,forecast) if cfg.forecast else 0.
        demand={g:wait[g]+inflow*count.get(g,0)/sum(count.values()) for g in G}
        factor=min(1.,sum(free.values())/max(1.e-12,sum(demand.values())))
        admitted={g:(0. if cfg.debt_only else factor*demand[g]) for g in G}
        for g in G:pressure[g].append(market(returns[g],admitted[g],free[g])[0])
        for i in flex:
            g=pref[i]
            others=max(0.,returns[g]-S[i][k]*need_factor(i))
            Q=market(others,admitted.get(g,0.),free.get(g,0.))[1] if cfg.recovery else 0.
            recovery[i].append(Q)
    C={(i,g):price(S[i],pressure[g],recovery[i],weight(i)) for i in flex for g in slots}
    dest,info=route(flex,old,pref,C)
    info.update(two_or_more=1,distinct=1)
    if dest==flex:return base,info
    out=_assign_beds(ward|dest,z,prev)
    assert out.keys()==base.keys() and len(set(out.values()))==len(out)
    assert all((z[out[i]]==pref[i])==(ward[i]==pref[i]) for i in base)
    assert all((out[i]!=prev[i])==(base[i]!=prev[i]) for i in prev)
    assert all(z[out[i]]==ward[i] for i in base if i not in flex)
    return out,info

class Routed(CARE):
    def __init__(self,*args,route_cfg,**kw):
        super().__init__(*args,care=Config(promote=route_cfg.promote),**kw)
        self.routing=route_cfg
    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        # Histories through the previous period. Mover/mismatch identities do not change.
        debt=self.debt.copy();moves=self.move_counts.copy()
        a=super().decide(rows,zones,prev,M,admitted,tick,arrivals)
        out,log=rearrange(rows,zones,prev,a,admitted,tick,arrivals,self.forecast,self.design,
                          self.knots,debt,moves,self.routing)
        self.opportunities.update(log)
        if out!=a:
            by={r['pid']:r for r in rows}
            self.last_audit.update(pre_route_cost=self.last_audit['forecast_cost'],candidate_path='overflow_route',
                forecast_cost=sum(max(1,by[i]['remaining_est_steps'])*(100+self.pressure.get(zones[b],0)) for i,b in out.items() if zones[b]!=by[i]['zone']))
        return out
