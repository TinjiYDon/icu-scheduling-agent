"""Restricted stochastic recourse by copying or retaining incumbent destinations.

The shadow process and the executed process are different. Copying a destination
refers to a ward. A patient remaining in their ward always keeps their physical bed.
"""
from collections import Counter
from itertools import combinations

from clinical_los_policy import clinical_paths
from coupled_recourse import GROUPS, groups
from evaluation import check_assignment, state_rows
from multistage_policy import visible_features
from exact import _assign_beds
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig


def options(prev, targets, pref, zones, M, room, global_room, terminal=False):
    """Enumerate all feasible reverse-arc subsets, including complete repair."""
    old = {p: zones[b] for p,b in prev.items()}
    changed = sorted(p for p in prev if targets[p] != old[p])
    if any(old[p]==pref[p] for p in changed):
        raise AssertionError("shadow would move a matched incumbent")
    slack = Counter(zones.values())
    slack.subtract(targets.values())
    for n in range(max(0,len(changed)-M),1 if terminal else len(changed)+1):
        for keep in combinations(changed,n):
            spare = slack.copy()
            spare.update(targets[p] for p in keep)
            spare.subtract(old[p] for p in keep)
            if min(spare.values())<0:
                continue
            extra = tuple(p for p in keep if pref[p]==targets[p])
            if len(extra)<=global_room and all(sum(p in members for p in extra)<=count for members,count in room):
                yield keep,extra


def forecast_paths(rows, prev, admitted, tick, arrivals, H, S, seed, forecast, knots,
                   zones, shadow, M, design, pressure, occupied, shadow_regret):
    """Use a nonanticipating pressure-policy shadow on clinical forecast paths."""
    worlds = clinical_paths(rows,prev,admitted,tick,arrivals,H,S,seed,forecast,knots,
                            "clinical",beds=len(zones))
    for path in worlds:
        a = {**admitted,**{p:tick for p in shadow if p not in prev}}
        current = dict(shadow)
        policy = PressureGuardedPolicy(GuardConfig(regret_bp=100),pressure,"pressure_queue")
        policy.total_occupied,policy.total_regret=occupied,shadow_regret
        steps = []
        for h in range(tick+1,tick+H+1):
            before = {p:b for p,b in current.items() if a[p]+path["patients"][p]["service_steps"]>h}
            visible = state_rows(path,h,before,a)
            visible_features(visible,path["patients"],design,a,before,h)
            current = policy(visible,zones,before,M)
            a.update({p:h for p in current if p not in before})
            steps.append((h,visible,before,current))
        yield steps


def projected(keep, extra, paths, old, targets, exposure, spent, gs, rates, regret, occupied,
              terminal, price, zones, M, cap):
    """Score relative to immediate repair using simulated physical movements.

    On each path only the original outstanding block can be carried. Retain
    feasible survivors, otherwise repair as many as required. Every outstanding
    deviation at the planning edge costs one move. An infeasible path vetoes
    the candidate. Future arrivals are never read from the evaluation scenario.
    """
    savings=burden=0
    for path in paths:
        actual={**targets,**{p:old[p] for p in keep}}
        total,loss=exposure.copy(),spent.copy()
        loss.update(g for p in extra for g in gs[p])
        used=regret
        count=occupied
        active=keep
        savings+=len(keep)
        burden+=len(extra)
        for h,visible,prior,current in path:
            before=_assign_beds({p:actual[p] for p in prior},zones,{})
            by={r["pid"]:r for r in visible}
            membership={p:groups(by[p]) for p in current}
            total.update(g for p in current for g in membership[p])
            count+=len(current)
            target={p:zones[b] for p,b in current.items()}
            guard=PressureGuardedPolicy(GuardConfig(regret_bp=100),{},"pressure_queue")
            guard(visible,zones,before,M)
            dstar=guard.last_audit["minimum_mismatch"]
            sf=check_assignment(visible,zones,prior,M,current)
            room=[({p for p in current if g in membership[p]},total[g]*rates[g]//10000-loss[g]) for g in GROUPS]
            limit=cap if 4*(len(visible)-len(zones))>=len(zones) else 0
            choices=[(k,e) for k,e in options(before,target,{p:by[p]["zone"] for p in current},
                     zones,M,room,min(limit,dstar+count//100-used-sf[4]),h==terminal)
                     if set(k)<=set(active)]
            if not choices:
                return -float("inf"),None,None
            active,missing=max(choices,key=lambda v:(len(v[0]),-len(v[1])))
            actual={**target,**{p:actual[p] for p in active}}
            savings+=sf[5]-sum(actual[p]!=zones[b] for p,b in before.items())
            burden+=len(missing)
            used+=max(0,sf[4]+len(missing)-dstar)
            loss.update(g for p in missing for g in membership[p])
        savings-=len(active)
    return savings-price*burden,savings,burden


class Recoverable:
    def __init__(self,rule,initial,knots,forecast,seed,design,pressure,terminal=59):
        self.design,self.pressure=design,pressure
        self.shadow_regret=0
        self.rule,self.shadow,self.knots,self.forecast,self.seed = rule,dict(initial),knots,forecast,seed
        self.terminal=terminal
        self.exposure,self.spent=Counter(),Counter()
        self.occupied=self.regret=0
        self.credit=Counter()
        self.audit=[]

    def decide(self, rows,zones,prev,M,shadow,admitted,tick,arrivals):
        before = {p:self.shadow[p] for p in prev}
        by = {r["pid"]:r for r in rows}
        sf = check_assignment(rows,zones,before,M,shadow)
        old = {p:zones[b] for p,b in prev.items()}
        targets = {p:zones[b] for p,b in shadow.items()}
        pref = {p:by[p]["zone"] for p in shadow}
        gs = {p:groups(by[p]) for p in shadow}
        self.occupied += len(shadow)
        self.exposure.update(g for p in shadow for g in gs[p])
        lower = PressureGuardedPolicy(GuardConfig(regret_bp=100),{}, "pressure_queue")
        lower(rows,zones,prev,M)
        dstar = lower.last_audit["minimum_mismatch"]
        if before!=prev:
            lower=PressureGuardedPolicy(GuardConfig(regret_bp=100),{},"pressure_queue")
            lower(rows,zones,before,M)
        self.shadow_regret+=max(0,sf[4]-lower.last_audit["minimum_mismatch"])
        available = self.occupied//100-self.regret
        rates = {g:self.rule.high_bp if g in ("high","protected") else self.rule.bp for g in GROUPS}
        room = [({p for p in shadow if g in gs[p]},self.exposure[g]*rates[g]//10000-self.spent[g]) for g in GROUPS]
        # Reserve the original non-congested mismatch allowance for the
        # reference policy. Only take new options during active queueing.
        cap = self.rule.cap if 4*(len(rows)-len(zones))>=len(zones) else 0
        values = list(options(prev,targets,pref,zones,M,room,
                     min(cap,dstar+available-sf[4]),tick==self.terminal))
        if not values:
            raise AssertionError(f"No admissible repair at {tick}, shadow excess {sf[4]-dstar}, room {available}")
        saved = burden = 0
        H = min(self.terminal-tick, self.rule.horizon)
        if H and len(values)>1:
            seed = (self.seed*1000003+tick*9176+229117)%2**32
            paths = list(forecast_paths(rows,prev,admitted,tick,arrivals,H,self.rule.samples,seed,
                                        self.forecast,self.knots,zones,shadow,M,self.design,self.pressure,
                                        self.occupied,self.shadow_regret))
            scores = [projected(k,e,paths,old,targets,self.exposure,self.spent,gs,rates,
                                self.regret+max(0,sf[4]+len(e)-dstar),self.occupied,self.terminal,
                                self.rule.price,zones,M,self.rule.cap)
                      for k,e in values]
            best = max(range(len(values)),key=lambda j:(scores[j][0],-len(values[j][1]),-len(values[j][0])))
            if scores[best][1] is None:
                best=min(range(len(values)),key=lambda j:len(values[j][0]))
            (keep,extra),(_,saved,burden) = values[best],scores[best]
        else:
            keep,extra = max(values,key=lambda pair:(len(pair[0]),-len(pair[1])))
        self.spent.update(g for p in extra for g in gs[p])
        plan = _assign_beds({**targets,**{p:old[p] for p in keep}},zones,prev)
        f = check_assignment(rows,zones,prev,M,plan)
        self.regret += max(0,f[4]-dstar)
        if f[4]!=sf[4]+len(extra) or self.regret>self.occupied//100:
            raise AssertionError("mismatch ledger failed")
        for p in prev:
            self.credit[p] += int(before[p]!=shadow[p])-int(prev[p]!=plan[p])
            if self.credit[p]<int(p in keep):
                raise AssertionError("personal repair reserve failed")
        self.shadow = dict(shadow)
        self.audit.append(dict(t=tick,slack=0,delta_r=f[5]-sf[5],delta_d=f[4]-sf[4],dstar=dstar,
                               regret=self.regret,limit=self.occupied//100,divergence=len(keep),
                               first_loss=0,match_over=0,options=len(values),held=list(keep),
                               forecast_saved=saved,forecast_burden=burden,
                               evaluated=bool(H and len(values)>1)))
        return plan

