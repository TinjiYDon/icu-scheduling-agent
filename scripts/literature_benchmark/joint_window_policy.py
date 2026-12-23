"""Online local search over admission, first ward and return timing."""
from collections import Counter
from dataclasses import dataclass

from clinical_los_policy import clinical_admission_cost, clinical_paths
from evaluation import check_assignment, state_rows
from exact import _assign_beds
from multistage_policy import visible_features
from multistage_policy_v2 import legacy_waiting_cost, waiting_policy, severe
from proactive_refinement_policy import ProactivePolicy, ProactiveConfig


@dataclass(frozen=True)
class Change:
    outgoing: str
    incoming: str
    hold: str | None
    plan: dict
    price: int


def opportunities(rows,zones,prev,ref,excluded):
    """Exchange equal-score ordinary requests and optionally postpone one return.

    A direct exchange converts a miss to a match. A postponed ordinary return
    requires an additional matched entrant and one fewer physical move.
    """
    by={r["pid"]:r for r in rows}
    wards={p:zones[b] for p,b in ref.items()}
    returns=[p for p in sorted(prev) if ref[p]!=prev[p] and
             wards[p]==by[p]["zone"] and not severe(by[p]) and p not in excluded]
    new=ref.keys()-prev.keys()
    lowest=min((by[p]["score"] for p in new),default=13)
    pending=sorted(p for p in by.keys()-ref.keys() if not severe(by[p]))
    for h in sorted(new):
        r=by[h]
        if severe(r) or h in excluded or wards[h]==r["zone"]:
            continue
        for p in [None]+[i for i in returns if zones[prev[i]]==wards[h]]:
            target=wards[h] if p is None else wards[p]
            for q in [h]+pending:
                if by[q]["zone"]!=target or by[q]["score"]!=r["score"]:
                    continue
                if q!=h and r["wait_steps"]>=6 and r["score"]>lowest:
                    continue
                assigned=dict(wards)
                del assigned[h]
                if p is not None:
                    assigned[p]=zones[prev[p]]
                assigned[q]=target
                yield Change(h,q,p,_assign_beds(assigned,zones,prev),
                             by[q]["waiting_cost"]-r["waiting_cost"])


def recall(by,zones,prev,plan,reserved):
    """Use an eligible ordinary place without losing score, match or age priority."""
    if reserved is None or reserved in plan or reserved not in by or severe(by[reserved]):
        return plan,None
    new=plan.keys()-prev.keys()
    choices=[]
    for p in new:
        row=by[p]
        if severe(row) or row["score"]!=by[reserved]["score"] or row["wait_steps"]>=6:
            continue
        g=zones[plan[p]]
        if g==row["zone"] and g!=by[reserved]["zone"]:
            continue
        choices.append((g!=by[reserved]["zone"],row["wait_steps"],p))
    if not choices:
        return plan,None
    p=min(choices)[2]
    a=dict(plan)
    a[reserved]=a.pop(p)
    return a,p


def future_value(solver,change,path,rows,zones,prev,admitted,tick,M,arrivals,recall_first):
    """Evaluate one action with the same nonanticipating continuation on each path."""
    plan=change.plan
    f=check_assignment(rows,zones,prev,M,plan)
    g=solver.last_audit
    charge=max(0,f[4]-g["minimum_mismatch"])
    continuation=waiting_policy(solver.pressure,solver.total_occupied,
                                solver.total_regret-g["regret"]+charge,
                                solver.total_low_admitted,solver.total_score_loss)
    started={**admitted,**{p:tick for p in plan if p not in prev}}
    history=list(arrivals)
    demand=path["patients"]
    removed=change.outgoing
    totals=Counter()
    def count(observed,prior,chosen):
        for row in observed:
            p=row["pid"]
            if p in chosen:
                move=int(p in prior and prior[p]!=chosen[p])
                miss=int(zones[chosen[p]]!=row["zone"])
                totals["moves"]+=move
                totals["miss"]+=miss
                if row["score"]>=4:
                    totals["high_miss"]+=miss
                    totals["high_moves"]+=move
                if not severe(row):
                    totals["ordinary_moves"]+=move
            else:
                totals["weighted"]+=row["W"]
                totals["ordinary_wait"]+=int(row["initial_score"]<4)
                totals["high_wait"]+=int(row["initial_score"]>=4)
    count(rows,prev,plan)
    for h in range(tick+1,path["horizon"]):
        before={p:b for p,b in plan.items() if started[p]+demand[p]["service_steps"]>h}
        observed=state_rows(path,h,before,started)
        visible_features(observed,demand,solver.design,started,before,h)
        history.append(sum(r["arrival"]==h and r["pid"] not in before for r in observed))
        legacy_waiting_cost(observed,before,started,h,solver.prior_forecast,zones,history)
        plan=continuation(observed,zones,before,M)
        if recall_first and h<=tick+2 and removed not in started:
            original=plan
            plan,_=recall({r["pid"]:r for r in observed},zones,before,original,removed)
            if plan!=original:
                d=check_assignment(observed,zones,before,M,plan)[4]
                audit=continuation.last_audit
                continuation.total_regret+=max(0,d-audit["minimum_mismatch"])-audit["regret"]
        count(observed,before,plan)
        started.update({p:h for p in plan.keys()-before.keys()})
    totals["late"]=int(removed is not None and started.get(removed,10**6)>tick+2)
    totals["end"]=sum(zones[b]!=demand[p]["zone"] for p,b in plan.items())
    return totals


RULES=("immediate","forecast","reserved","recall","chance","unanimous")


def screen_recall(solver,changes,rows,zones,prev,admitted,tick,M,arrivals,threshold):
    """Minimize the estimated tail risk of a two-period admission exchange.

    Only use a new priority reservation if the original patient is likely
    to enter on time. One displaced ordinary request may be recalled into
    an otherwise equivalent slot. Reassess on a fresh draw before execution.
    """
    seed=(solver.seed*1000003+tick*9176+420191)%2**32
    def assess(choices,n,draw):
        worlds=clinical_paths(rows,prev,admitted,tick,arrivals,2,n,draw,
                              solver.forecast,solver.knots,"clinical",beds=len(zones))
        return [sum(future_value(solver,c,path,rows,zones,prev,admitted,tick,
                                 M,arrivals,True)["late"] for path in worlds)/n for c in choices]
    risks=assess(changes,12,seed)
    good=[i for i,v in enumerate(risks) if v<=threshold]
    if not good:
        return None,dict(screen=0,risk=min(risks))
    j=min(good,key=lambda i:(risks[i],changes[i].hold is None,changes[i].price))
    check=assess([changes[j]],16,(seed+1357913579)%2**32)[0]
    return (changes[j] if check<=threshold else None),dict(screen=len(good),risk=risks[j],test_risk=check)


def compare(solver,changes,rows,zones,prev,admitted,tick,M,arrivals,ref,reserved):
    """Look ahead 12 hours, including two-step priority recall when requested."""
    anchor=Change(None,None,None,ref,0)
    horizon=min(6,59-tick)
    seed=(solver.seed*1000003+tick*9176+541093)%2**32
    if horizon<2:
        return None,{}
    def table(picks,n,rng):
        worlds=clinical_paths(rows,prev,admitted,tick,arrivals,horizon,n,rng,
                              solver.forecast,solver.knots,"clinical",beds=len(zones))
        def value(candidate):
            return sum((future_value(solver,candidate,path,rows,zones,prev,admitted,tick,
                                     M,arrivals,reserved) for path in worlds),Counter())
        v=value(anchor)
        result=[]
        for c in picks:
            scores=value(c)
            delta={k:(scores[k]-v[k])/n for k in ("moves","miss","high_miss","high_moves",
                   "ordinary_moves","weighted","ordinary_wait","high_wait","late","end")}
            delta["cost"]=delta["moves"]+.25*delta["end"]+.03*delta["miss"]
            delta["ok"]=(delta["cost"]<0 and delta["moves"]<=0 and delta["high_moves"]<=0
                         and delta["ordinary_moves"]<=0 and delta["high_miss"]<=0
                         and delta["high_wait"]<=0 and delta["weighted"]<=0
                         and delta["ordinary_wait"]<=0 and (not reserved or delta["late"]<=.25))
            result.append(delta)
        return result
    initial=table(changes,8,seed)
    good=[i for i,v in enumerate(initial) if v["ok"]]
    if not good:
        return None,dict(screen=0)
    j=min(good,key=lambda i:(initial[i]["cost"],changes[i].price))
    check=table([changes[j]],10,(seed+1357913579)%2**32)[0]
    return (changes[j] if check["ok"] else None),dict(screen=len(good),estimate=initial[j],check=check)


class JointPolicy(ProactivePolicy):
    def __init__(self,mode,pressure,design,forecast,prior_forecast,seed,knots):
        super().__init__(ProactiveConfig(300,"placement",4),pressure,design,forecast,prior_forecast,seed,knots)
        self.mode=mode
        self.affected=set()
        self.pending=None
        self.events=[]

    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        ref=super().decide(rows,zones,prev,M,admitted,tick,arrivals)
        return self.select(rows,zones,prev,M,admitted,tick,arrivals,ref)

    def select(self,rows,zones,prev,M,admitted,tick,arrivals,ref):
        by={r["pid"]:r for r in rows}
        chosen=ref
        rec=dict(t=tick,options=0)
        if self.pending is not None:
            h,deadline=self.pending
            if h in ref:
                self.pending=None
            else:
                chosen,other=recall(by,zones,prev,ref,h)
                if other:
                    rec.update(recalled=h,displaced=other)
                    self.affected.add(other)
                    self.pending=None
                elif deadline<=tick:
                    rec["expired"]=h
                    self.pending=None
            # Do not start a new exchange during the reservation.
        elif tick<=57 and ref.keys()!=prev.keys() and len(by)>len(zones):
            costs=[dict(r) for r in rows]
            clinical_admission_cost(costs,zones,prev,admitted,tick,arrivals,self.forecast,
                                    self.knots,mode="clinical",horizon=48,age_weight=.1)
            candidates=sorted(opportunities(costs,zones,prev,ref,self.affected),
                              key=lambda x:(x.hold is None,x.price,x.incoming,x.outgoing))
            rec["options"]=len(candidates)
            if candidates:
                if self.mode in ("immediate","recall"):
                    c=candidates[0]
                elif self.mode in ("chance","unanimous"):
                    threshold=.25 if self.mode=="chance" else 0.
                    c,info=screen_recall(self,candidates[:4],rows,zones,prev,admitted,tick,M,arrivals,threshold)
                    rec.update(info)
                else:
                    c,info=compare(self,candidates[:4],rows,zones,prev,admitted,tick,M,arrivals,ref,self.mode=="reserved")
                    rec.update(info)
                if c:
                    chosen=c.plan
                    rec.update(outgoing=c.outgoing,incoming=c.incoming,held=c.hold,price=c.price)
                    self.affected.update([c.incoming,c.outgoing])
                    if c.hold:
                        self.affected.add(c.hold)
                    if self.mode in ("reserved","recall","chance","unanimous") and c.outgoing!=c.incoming:
                        self.pending=(c.outgoing,tick+2)
        if chosen!=ref:
            b=check_assignment(rows,zones,prev,M,ref)
            f=check_assignment(rows,zones,prev,M,chosen)
            assert f[1]==b[1] and f[4]<=b[4] and f[5]<=b[5]
            assert all(zones.get(chosen.get(p))==zones.get(ref.get(p)) for p,row in by.items() if severe(row))
            assert all(chosen[p]==prev[p] or chosen[p]==ref[p] for p in prev)
            self.move_counts.subtract(p for p,b in prev.items() if ref[p]!=b and chosen[p]==b)
            guard=self.last_audit
            self.total_regret+=max(0,f[4]-guard["minimum_mismatch"])-guard["regret"]
            rec.update(reference=ref,immediate_saved=b[5]-f[5],immediate_matches=b[4]-f[4])
        self.events.append(rec)
        return chosen

