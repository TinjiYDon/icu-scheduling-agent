"""Sample-based selection of nonpreferred wards with matching-preserving flow."""
from collections import Counter
from itertools import combinations

from ortools.graph.python import min_cost_flow

from clinical_los_policy import clinical_paths
from evaluation import check_assignment, state_rows
from exact import _assign_beds
from multistage_policy import visible_features
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig


def project(old, prior, target, pref, caps):
    """Minimize (lateral moves, non-reference moves, Hamming distance).

    A shadow return forces a return in the executed plan. For the other
    incumbents prefer staying, then use only shadow-authorized movers.
    """
    direct = {p:g for p,g in target.items() if pref[p]==g}
    free = caps.copy()
    free.subtract(direct.values())
    wrong = sorted(target.keys()-direct.keys())
    # Try the zero-lateral, same-entry destination projection first.
    simple = {p:old.get(p,target[p]) for p in wrong}
    if not Counter(simple.values())-free:
        if all(g==target[p] for p,g in simple.items()) or not (simple.keys()-old.keys()):
            return {**direct,**simple}
    flow = min_cost_flow.SimpleMinCostFlow()
    n=len(wrong)
    sink=n+len(caps)
    ward={g:i+n for i,g in enumerate(sorted(caps))}
    for g,j in ward.items():
        flow.add_arc_with_capacity_and_unit_cost(j,sink,free[g],0)
    flow.set_node_supply(sink,-n)
    arcs={}
    for i,p in enumerate(wrong):
        flow.set_node_supply(i,1)
        for g,j in ward.items():
            if not free[g] or g==pref[p]:
                continue
            lateral=int(p in old and g!=old[p])
            extra=lateral*int(prior.get(p)==target[p])
            cost=(lateral*(n+1)+extra)*(n+1)+int(g!=target[p])
            arcs[p,g]=flow.add_arc_with_capacity_and_unit_cost(i,j,1,cost)
    if flow.solve()!=flow.OPTIMAL:
        raise AssertionError("shadow should witness feasibility of unconstrained assignment")
    return {**direct,**{p:g for (p,g),a in arcs.items() if flow.flow(a)}}


def proposals(base,old,target,pref,caps):
    """Only initially wrong newcomers may change their first destination."""
    yield base
    entrants = sorted(p for p,g in base.items() if p not in old and g!=pref[p])
    spare = caps.copy()
    spare.subtract(base.values())
    for i in entrants:
        for g in sorted(spare):
            if spare[g]>0 and g!=pref[i]:
                yield {**base,i:g}
    for i,j in combinations(entrants,2):
        if base[i]!=base[j] and base[j]!=pref[i] and base[i]!=pref[j]:
            yield {**base,i:base[j],j:base[i]}


def paths_for_projection(rows,prev,admitted,tick,arrivals,H,S,seed,model,knots,zones,
                         shadow,M,design,pressure,occupied,regret):
    worlds = clinical_paths(rows,prev,admitted,tick,arrivals,H,S,seed,model,knots,"clinical",beds=len(zones))
    for path in worlds:
        a = {**admitted,**{p:tick for p in shadow if p not in prev}}
        reference = dict(shadow)
        policy=PressureGuardedPolicy(GuardConfig(regret_bp=100),pressure,"pressure_queue")
        policy.total_occupied,policy.total_regret=occupied,regret
        sequence=[]
        for h in range(tick+1,tick+H+1):
            before = {p:b for p,b in reference.items() if a[p]+path["patients"][p]["service_steps"]>h}
            visible=state_rows(path,h,before,a)
            visible_features(visible,path["patients"],design,a,before,h)
            reference=policy(visible,zones,before,M)
            a.update({p:h for p in reference if p not in before})
            sequence.append(({p:zones[b] for p,b in before.items()},
                             {p:zones[b] for p,b in reference.items()},{p["pid"]:p["zone"] for p in visible}))
        yield sequence


def evaluate_path(plan,path,caps,M):
    """Future cost is the physical movement difference plus a terminal reserve."""
    extra=diff=0
    for prior,target,pref in path:
        old={p:plan[p] for p in prior}
        if old==prior:
            return diff,extra,0
        plan=project(old,prior,target,pref,caps)
        moved={p for p in old if plan[p]!=old[p]}
        if len(moved)>M:
            return 10000,10000,10000
        authorized={p for p in prior if prior[p]!=target[p]}
        diff+=len(moved)-len(authorized)
        extra+=len(moved-authorized)
    return diff,extra,sum(plan[p]!=target[p] for p in plan)


class WardRecourse:
    def __init__(self,rule,initial,knots,forecast,seed,design,pressure):
        self.rule,self.shadow,self.knots,self.forecast,self.seed=rule,dict(initial),knots,forecast,seed
        self.design,self.pressure=design,pressure
        self.audit=[]
        self.occupied=self.regret=self.shadow_regret=0

    def decide(self, rows,zones,prev,M,shadow,admitted,tick,arrivals):
        before={p:self.shadow[p] for p in prev}
        sf=check_assignment(rows,zones,before,M,shadow)
        prior={p:zones[b] for p,b in before.items()}
        target={p:zones[b] for p,b in shadow.items()}
        pref={r["pid"]:r["zone"] for r in rows}
        old={p:zones[b] for p,b in prev.items()}
        caps=Counter(zones.values())
        self.occupied+=len(shadow)
        def dmin(previous):
            guard=PressureGuardedPolicy(GuardConfig(regret_bp=100),{},"pressure_queue")
            guard(rows,zones,previous,M)
            return guard.last_audit["minimum_mismatch"]
        dstar=dmin(prev)
        self.regret+=max(0,sf[4]-dstar)
        self.shadow_regret+=max(0,sf[4]-(dstar if prior==old else dmin(before)))
        base=project(old,prior,target,pref,caps)
        H=min(59-tick,self.rule.horizon)
        choices=list(proposals(base,old,target,pref,caps)) if H else [base]
        selected=proposed=0
        forecast_delta=validation_delta=None
        if len(choices)>1:
            seed=(self.seed*1000003+tick*9176+810677)%2**32
            def assess(plans,count,draw):
                paths=list(paths_for_projection(rows,prev,admitted,tick,arrivals,H,count,draw,
                            self.forecast,self.knots,zones,shadow,M,self.design,self.pressure,
                            self.occupied,self.shadow_regret))
                costs=[[evaluate_path(plan,path,caps,M) for path in paths] for plan in plans]
                def changes(worlds):
                    d=sum(x[0]-y[0] for x,y in zip(worlds,costs[0]))
                    e=sum(x[1]-y[1] for x,y in zip(worlds,costs[0]))
                    tail=sum(x[2]-y[2] for x,y in zip(worlds,costs[0]))
                    return (d+self.rule.price*tail,d,e,tail)
                return [changes(worlds) for worlds in costs]
            table=assess(choices,self.rule.samples,seed)
            proposed=min(range(len(choices)),key=lambda i:table[i])
            forecast_delta=table[proposed]
            if forecast_delta[0]<0 and forecast_delta[1]<0:
                confirm=assess([base,choices[proposed]],self.rule.samples+2,(seed+1357913579)%2**32)
                validation_delta=confirm[1]
                if validation_delta[0]<0 and validation_delta[1]<0:
                    selected=proposed
        choice=choices[selected]
        plan=_assign_beds(choice,zones,prev)
        f=check_assignment(rows,zones,prev,M,plan)
        if (plan.keys()!=shadow.keys() or any((g==pref[p])!=(target[p]==pref[p]) for p,g in choice.items())
            or any(plan[p]!=b and zones[b]==pref[p] for p,b in prev.items())):
            raise AssertionError("match or roster discrepancy")
        extras=[p for p,g in old.items() if g!=choice[p] and prior[p]==target[p]]
        self.shadow=dict(shadow)
        self.audit.append(dict(t=tick,slack=len(extras),extras=extras,delta_r=f[5]-sf[5],delta_d=f[4]-sf[4],
                      dstar=dstar,regret=self.regret,limit=self.occupied//100,
                      divergence=sum(choice[p]!=target[p] for p in choice),first_loss=0,match_over=0,
                      options=len(choices),proposed=proposed,selected=selected,
                      forecast_delta=forecast_delta,validation_delta=validation_delta))
        return plan

