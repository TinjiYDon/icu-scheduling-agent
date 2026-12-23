"""Controlled changes to the actual root. Forecast continuations retain the common policy."""
import math,inspect
from functools import lru_cache
from certified_policy import bind
from pressure_exact import GuardedPolicy,PressureGuardedPolicy
from stability_model import GuardConfig
from dataclasses import replace
from multistage_forecast_v2 import arrival_mean
from multistage_frontier import generate_candidates
from proactive_refinement_policy import ProactivePolicy
from certified_policy import CertifiedPolicy
from dual_policy import clinical_decide,DualPolicy
from waiting_model import WaitingPolicy
from multistage_policy_v2 import waiting_policy
from balanced_proactive_solver import solve_proactive
from paper_data import OUT,read

@lru_cache(None)
def final_variant(name):
    if name=='abl_base':
        def base(*a,**kw):
            kw['high_dest_pressure']={g:4*p for g,p in a[6].items()}
            return solve_proactive(*a,**kw)
        return base
    source=inspect.getsource(solve_proactive)
    if name=='abl_fixed':
        key='possible = _eligible(ordinary, score, price, count, cutoff, floor_score, ceiling)'
        assert source.count(key)==1
        source=source.replace(key,'possible = new_low')
    else:
        # Keep all four sets for counting, pricing and individual locks.
        active="('high','lower')" if name=='abl_current' else '()'
        source=source.replace('for g, members in groups.items():\n        if len(forced',f'for g, members in groups.items():\n        if g not in {active}:continue\n        if len(forced')
        source=source.replace('for g in groups)','for g in groups if g in '+active+')')
        source=source.replace('        model.add(sum(v for p, v in moves.items()',f'        if g in {active}:model.add(sum(v for p, v in moves.items()')
        source=source.replace('        model.add(matches[g] >=',f'        if g in {active}:model.add(matches[g] >=')
        source=source.replace('    d = len(risk) - sum(match.values())','    model.add(r <= anchor["R"])\n    d = len(risk) - sum(match.values())')
        assert source.count(active)>=4
    scope=dict(solve_proactive.__globals__)
    exec(compile(source,'paper_ablation_'+name,'exec'),scope)
    return scope['solve_proactive']

def budget_class(name,expected):
    class Alternative(PressureGuardedPolicy):
        def solve(self,rows,zones,previous,max_moves):
            n=min(len(rows),len(zones));q=len(rows)-n
            remaining=(self.total_occupied+n)//100-self.total_regret
            allowance=min(remaining,math.ceil(.025*n))
            if name=='abl_zero':allowance=0
            if name not in ('abl_zero','abl_open'):
                if name.startswith('abl_budget_'):x,y=map(int,name.split('_')[-2:])
                else:x,y=read(OUT/'selection.json')['budget']
                strict=GuardedPolicy(GuardConfig(static_allowance=0),self.pressure)
                strict(rows,zones,previous,max_moves)
                dstar=strict.last_audit['minimum_mismatch']
                target=max(0,math.floor((x*q+y*expected)/100)-dstar)
                allowance=min(allowance,target)
            other=GuardedPolicy(GuardConfig(static_allowance=allowance),self.pressure)
            other.total_occupied=self.total_occupied;other.total_regret=self.total_regret
            plan=other(rows,zones,previous,max_moves)
            self.last_audit=other.last_audit;self.last_stats=other.last_stats
            self.last_audit['cumulative_limit']=(self.total_occupied+n)//100
            self.total_occupied=other.total_occupied;self.total_regret=other.total_regret
            assert self.total_regret<=self.total_occupied//100
            return plan
        __call__=solve
    return Alternative
def make(name,*args):
    if name in ['abl_fixed','abl_base','abl_current','abl_total']:
        po=DualPolicy(*args)
        if name in ('abl_current','abl_total'):
            from collections import Counter
            class ActiveLedger(Counter):
                def update(self,changes=None):
                    if changes:
                        super().update({g:v for g,v in changes.items() if name=='abl_current' and g in ('high','lower')})
            po.match_loss=ActiveLedger()
        po._decide=bind(ProactivePolicy.decide,solve_proactive=final_variant(name))
        return po
    class Budget(DualPolicy):
        def decide(self,rows,zones,prev,M,ad,t,arr):
            # Diagnostic only: artificial initial credit above all 60 possible
            # period charges, never used for physical outcomes or exposure.
            if name=='abl_uncapped' and t==0:self.total_occupied=100*60*len(zones)
            expected=arrival_mean(arr,len(zones),min(6,59-t),self.forecast)
            cls=budget_class(name,expected)
            class Local(WaitingPolicy):
                solve=bind(WaitingPolicy.solve,PressureGuardedPolicy=cls)
                __call__=solve
            self.root_factory=bind(waiting_policy,WaitingPolicy=Local)
            self._clinical=bind(clinical_decide,generate_candidates=bind(generate_candidates,PressureGuardedPolicy=cls))
            return CertifiedPolicy.decide(self,rows,zones,prev,M,ad,t,arr)
    return Budget(*args)

