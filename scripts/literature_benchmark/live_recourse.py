"""Live research entry point for coupled recourse. No access to archived actions."""
from proactive_refinement_policy import ProactiveConfig, ProactivePolicy
from recoverable_recourse import Recoverable
from ward_recourse import WardRecourse


class LiveRecourse:
    """Maintain one independent shadow for any set of parallel research arms.

    Call once per time step with the currently visible rows including LOS curves,
    score history and historical estimates. Initial incumbents start at tick zero.
    """
    def __init__(self,initial,knots,seed,design,pressure,forecast,wait,rules):
        self.anchor=ProactivePolicy(ProactiveConfig(300,"placement",4),pressure,design,forecast,wait,seed,knots)
        self.arms={k:cls(cfg,initial,knots,forecast,seed,design,pressure) for k,(cls,cfg) in rules.items()}
        self.plans={k:dict(initial) for k in self.arms}
        self.baseline=dict(initial)
        self.admitted={p:0 for p in initial}
        self.arrivals=[]

    def decide(self,rows,zones,M):
        t=len(self.arrivals)
        visible={r["pid"] for r in rows}
        old={p:b for p,b in self.baseline.items() if p in visible}
        self.arrivals.append(sum(r["arrival"]==t and r["pid"] not in old for r in rows))
        self.baseline=self.anchor.decide(rows,zones,old,M,self.admitted,t,self.arrivals)
        for k,policy in self.arms.items():
            previous={p:self.plans[k][p] for p in old}
            plan=policy.decide(rows,zones,previous,M,self.baseline,self.admitted,t,self.arrivals)
            if plan.keys()!=self.baseline.keys():
                raise AssertionError("diverging admission streams")
            self.plans[k]=plan
        self.admitted.update({p:t for p in self.baseline.keys()-old.keys()})
        return self.baseline,self.plans

