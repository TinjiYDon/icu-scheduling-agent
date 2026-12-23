"""Exact one-exchange layer on a fully committed pressure0 root. No forecast truth."""
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from math import ceil,prod
from clinical_los_policy import conditional_release
from dual_policy import DualPolicy
from evaluation import check_assignment
from exact import _assign_beds

@dataclass(frozen=True)
class Config:
    promote:bool=False
    reserve:bool=False
    bridge:str='off'
    bp:int=20
    history:bool=True
    horizon:int=1

def choose(*,rows,z,prev,base,ad,t,M,knots,debt,moves,occ,charges,guard,spent,cfg):
    """Optimize within the no-op plus at most one two-person ward exchange."""
    assert cfg.bridge in ('off','strict','safe','raw','release')
    by={x['pid']:x for x in rows}
    pref={i:by[i]['zone'] for i in base}; ward={i:z[b] for i,b in base.items()}
    new=base.keys()-prev.keys()
    high={i for i in base if by[i]['score']>=4}
    prot=high|{i for i in base if by[i]['initial_score']>=4}
    offer=sorted(i for i in new-prot if ward[i]==pref[i])
    best=(0,0,0,0,0);picked=None
    reasons=Counter()
    cancharge=all(charges[g]+1<=occ[g]*cfg.bp//10000 for g in ('ordinary','lower'))
    def propose(key,i,j,kind):
        nonlocal best,picked
        reasons[kind+'_possible']+=1
        if key>best:
            best=key;picked=(i,j,kind)
    H=min(6,59-t)
    @lru_cache(None)
    def stay(i,h):
        age=t-ad[i] if i in prev else 0
        return float(1-conditional_release(knots,by[i]['clinical_cdf'],age,[h])[0])
    @lru_cache(None)
    def burden(g,h,exclude):
        need=sum((1+min(debt[i],6)/6 if cfg.history else 1)*stay(i,h)
            for i in sorted(prot) if ward[i]!=g and pref[i]==g)
        released=sum(1-stay(j,h) for j in sorted(base) if j!=exclude and ward[j]==g)
        unused=sum(x==g for x in z.values())-sum(x==g for x in ward.values())
        return min(1.,need/(1+released+unused))
    @lru_cache(None)
    def vacancy(g,q,h):
        members=[i for i in sorted(base) if ward[i]==g]
        if len(members)<sum(x==g for x in z.values()):return 1.
        return 1-prod(stay(j,h) for j in members if j!=q)
    if offer and (cfg.promote or cfg.reserve):
        for i in sorted(new):
            if ward[i]==pref[i]:continue
            for j in offer:
                if pref[i]!=pref[j]:continue
                if cfg.promote and cancharge and i in high:
                    gain=sum(stay(i,h)-stay(j,h)*.5 for h in range(0,H+1))
                    if gain>0:propose((2,0,round(1e6*gain),0,0),i,j,'promote')
                if cfg.reserve and i not in prot and H>0:
                    # Shorter occupancy on a preferred bed can unblock a long-mismatched protected patient.
                    diff=[stay(j,h)-stay(i,h) for h in range(1,H+1)]
                    gain=sum(d*(2*burden(pref[i],h,j)-1) for h,d in enumerate(diff,1))
                    if sum(diff)>0 and round(1e6*gain)>0:
                        propose((1,0,round(1e6*gain),0,0),i,j,'reserve')
    if offer and H>0 and cfg.bridge!='off':
        D=sum(ward[i]!=pref[i] for i in base)
        upper=min(guard['locked_mismatch'],guard['minimum_mismatch']+ceil(.025*len(base)))
        if len(rows)>len(z):
            upper=min(upper,guard['minimum_mismatch']+int(cfg.bridge!='strict'))
        else:upper=min(upper,guard['minimum_mismatch']+guard['allowance'])
        enough=spent+max(0,D+1-guard['minimum_mismatch'])<=guard['cumulative_limit']
        for i in sorted(prev):
            if ward[i] in (z[prev[i]],pref[i]) or z[prev[i]]==pref[i]:continue
            for j in offer:
                if ward[j]!=z[prev[i]]:continue
                reasons['lateral_pair']+=1
                if D+1>upper or not enough or not cancharge:continue
                h=min(H,cfg.horizon)
                both=stay(i,h)*stay(j,h) if h else 0.
                repair=both*(2-vacancy(ward[j],j,h)) if h else 0.
                if cfg.bridge in ('safe','strict') and repair>=1:continue
                if cfg.bridge=='release' and both>=.5:continue
                age=min(debt[i],6) if cfg.history else 0
                # Existing returns are locked. Among averted lateral moves favor repeat movers.
                propose((3,int(i in high),min(3,moves[i]),age,-round(1e6*repair)),i,j,'bridge')
    info=dict(kind='none',opportunities=dict(reasons))
    if not picked:return base,info
    i,j,kind=picked
    assign=dict(ward);assign[i],assign[j]=assign[j],assign[i]
    out=_assign_beds(assign,z,prev)
    assert set(out)==set(base) and len(set(out.values()))==len(out)
    assert all(z[out[k]]==pref[k] for k in prot if ward[k]==pref[k])
    oldmoves={k for k,b in prev.items() if base[k]!=b}
    assert {k for k,b in prev.items() if out[k]!=b}==oldmoves-({i} if kind=='bridge' else set())
    assert all(z[out[k]]==pref[k] for k in oldmoves if ward[k]==pref[k])
    assert all(z[out[k]]==ward[k] for k in base if k not in (i,j))
    info.update(kind=kind,pair=(i,j),key=best)
    return out,info

class CARE(DualPolicy):
    """Root action only. Every forecast branch still uses the frozen continuation model."""
    def __init__(self,*a,care,**kw):
        super().__init__(*a,**kw)
        self.care=care;self.debt=Counter();self.charges=Counter()
        self.events=[];self.opportunities=Counter()
    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        assert tick==len(self.events)
        spent=self.total_regret
        oldcounts=self.move_counts.copy()
        base=super().decide(rows,zones,prev,M,admitted,tick,arrivals)
        g=self.last_audit
        plan,info=choose(rows=rows,z=zones,prev=prev,base=base,ad=admitted,t=tick,M=M,knots=self.knots,
            debt=self.debt,moves=oldcounts,occ=self.occupancy,charges=self.charges,guard=g,spent=spent,cfg=self.care)
        self.opportunities.update(info['opportunities'])
        by={r['pid']:r for r in rows}
        kind=info['kind'];event={'kind':kind}
        if kind!='none':
            i,j=info['pair']
            f=check_assignment(rows,zones,prev,M,plan)
            fb=check_assignment(rows,zones,prev,M,base)
            assert f[1]==fb[1] and f[5]==fb[5]-int(kind=='bridge') and f[4]==fb[4]+int(kind=='bridge')
            if kind in ('promote','bridge'):
                self.charges.update(['ordinary','lower'])
            if kind=='bridge':
                self.move_counts[i]-=1
                if self.move_counts[i]==0:del self.move_counts[i]
            assert all(self.charges[k]<=self.occupancy[k]*self.care.bp//10000 for k in ('ordinary','lower'))
            regret=max(0,f[4]-g['minimum_mismatch'])
            self.total_regret=spent+regret
            assert self.total_regret<=g['cumulative_limit']
            event.update(pair=(i,j),baseR=fb[5],baseD=fb[4],old_ward=zones[base[j]],other=zones[base[i]],
                queued=len(rows)>len(zones),extra=f[4]>g['minimum_mismatch']+g['allowance'])
            exposure=sum(max(1,by[p]['remaining_est_steps'])*(100+self.pressure.get(zones[b],0))
                         for p,b in plan.items() if zones[b]!=by[p]['zone'])
            self.last_audit=dict(g,regret=regret,cumulative_regret=self.total_regret,credit=self.total_occupied-100*self.total_regret,
                                 forecast_cost=exposure,pre_exchange_cost=g['forecast_cost'],
                                 candidate_path='care_'+kind,care_root=event)
        oldcounts.update(i for i,b in prev.items() if plan[i]!=b)
        assert oldcounts==self.move_counts
        self.debt.update(i for i,b in plan.items() if zones[b]!=by[i]['zone'])
        self.events.append(event)
        return plan
