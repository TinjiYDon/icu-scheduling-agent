"""Assignment-dependent ward supply and potential demand from visible data."""
from collections import Counter
from hashlib import sha256
import json

import numpy as np

from clinical_los_policy import conditional_release
from multistage_forecast_v2 import arrival_mean

SCALE=1000
HORIZONS=(1,3,6)
PRIOR_STRENGTH=30


class WardDemandForecast:
    def __init__(self,model):
        self.model=model
        self.counts=Counter((g,int(s[0]>=4)) for g,s in zip(model._zones,model._scores))
        self.total=sum(self.counts.values())
        self.survival={}
        for group,n in self.counts.items():
            ward,high=group
            pool=[d for g,s,d in zip(model._zones,model._scores,model._durations) if g==ward and int(s[0]>=4)==high]
            self.survival[group]=[sum(d>h for d in pool)/n for h in range(max(HORIZONS)+1)]

    def history_update(self,observed,rows,prev,tick):
        observed.update((r["zone"],int(r["initial_score"]>=4)) for r in rows if r["arrival"]==tick and r["pid"] not in prev)

    def arrivals(self,zones,arrivals,observed,horizons):
        wards=sorted(set(zones.values()));end=max(horizons)
        counts=[0.]+[arrival_mean(arrivals,len(zones),h,self.model) for h in range(1,end+1)]
        increments=np.diff(counts);seen=sum(observed.values())
        prob={g:(PRIOR_STRENGTH*self.counts[g]/self.total+observed[g])/(PRIOR_STRENGTH+seen) for g in set(self.counts)|set(observed)}
        high={g:[] for g in wards};total={g:[] for g in wards};arr_h={g:[] for g in wards};arr_t={g:[] for g in wards}
        static_h={g:[] for g in wards};static_t={g:[] for g in wards}
        for g in wards:
            for h in horizons:
                z=[]
                for c in (0,1):
                    key=(g,c);p=prob.get(key,0.);surv=self.survival.get(key,[1.]*(end+1))
                    z.append(sum(increments[j-1]*p*surv[h-j] for j in range(1,h+1)))
                high[g].append(round(SCALE*z[1]));total[g].append(round(SCALE*sum(z)))
                ph=prob.get((g,1),0.);pt=ph+prob.get((g,0),0.)
                arr_h[g].append(round(SCALE*counts[h]*ph));arr_t[g].append(round(SCALE*counts[h]*pt))
                sh=self.counts[g,1]/self.total;st=(self.counts[g,1]+self.counts[g,0])/self.total
                static_h[g].append(round(SCALE*counts[h]*sh));static_t[g].append(round(SCALE*counts[h]*st))
        return dict(arrival_high=high,arrival_total=total,arrival_count_high=arr_h,arrival_count_total=arr_t,
                    static_count_high=static_h,static_count_total=static_t)

    def project(self,rows,zones,prev,anchor,admitted,tick,arrivals,observed,knots,*,adaptive=True):
        horizons=tuple(h for h in HORIZONS if h<=59-tick)
        if not horizons:return None
        cap=Counter(zones.values());pending=[r for r in rows if r["pid"] not in prev]
        survival={}
        for r in rows:
            p=r["pid"];age=tick-admitted[p] if p in prev else 0
            survival[p]=[round(SCALE*(1-v)) for v in conditional_release(knots,r["clinical_cdf"],age,horizons)]
        qh=sum(r["pid"] not in anchor and r["score"]>=4 for r in pending)
        ql=sum(r["pid"] not in anchor and r["score"]<4 for r in pending)
        forecast=self.arrivals(zones,arrivals,observed if adaptive else Counter(),horizons)
        queue={r["pid"]:[] for r in pending}
        for j,h in enumerate(horizons):
            slots=max(0.,len(zones)-sum(survival[p][j] for p in anchor)/SCALE)
            new_high=sum(v[j] for v in forecast["arrival_count_high"].values())/SCALE
            new_total=sum(v[j] for v in forecast["arrival_count_total"].values())/SCALE
            need_high=qh+new_high;need_low=ql+new_total-new_high
            high_share=min(1.,slots/max(1.,need_high));low_share=min(1.,max(0.,slots-need_high)/max(1.,need_low))
            for r in pending:
                remaining=1-float(conditional_release(knots,r["clinical_cdf"],0,[max(0,h//2)])[0])
                queue[r["pid"]].append(round(SCALE*remaining*(high_share if r["score"]>=4 else low_share)))
        return dict(horizons=list(horizons),weights=[h-(horizons[j-1] if j else 0) for j,h in enumerate(horizons)],
                    capacity=dict(cap),survival=survival,queue_demand=queue,**forecast)


def projection_digest(projection):
    return sha256(json.dumps(projection,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()


def placement_release_prediction(rows,zones,prev,assignment,admitted,tick,knots,horizons):
    """Release of currently assigned cohort, without future placements."""
    out={mode:{g:[0]*len(horizons) for g in sorted(set(zones.values()))} for mode in ("clinical","score")}
    by_id={r["pid"]:r for r in rows}
    for p,b in assignment.items():
        age=tick-admitted[p] if p in prev else 0;g=zones[b]
        for mode in out:
            predicted=conditional_release(knots,by_id[p][mode+"_cdf"],age,horizons)
            for j,v in enumerate(predicted):out[mode][g][j]+=round(SCALE*float(v))
    return out


def forecast_errors(scenario,trace):
    """Observed-outcome errors computed after rollout, with no policy feedback."""
    patients,zones=scenario["patients"],scenario["zones"]
    admitted={p:0 for p in scenario["initial"]};totals=Counter();counts=Counter()
    for step in trace:
        t=step["t"];admitted.update({p:t for p in step["new"]})
        rec=step["guard"]["placement"].get("forecast_evaluation")
        if rec is None:continue
        for j,k in enumerate(rec["horizons"]):
            for g in sorted(set(zones.values())):
                new=[p for p,q in patients.items() if not q["incumbent"] and q["zone"]==g and t<q["arrival"]<=t+k]
                true_high=sum(patients[p]["scores"][0]>=4 for p in new);true_total=len(new)
                for key,actual in (("arrival_count_high",true_high),("arrival_count_total",true_total),
                                   ("static_count_high",true_high),("static_count_total",true_total)):
                    totals[key]+=abs(rec[key][g][j]/SCALE-actual);counts[key]+=1
                released=sum(zones[b]==g and admitted[p]+patients[p]["service_steps"]<=t+k for p,b in step["assignment"].items())
                for mode in ("clinical","score"):
                    key=mode+"_release";totals[key]+=abs(rec["release"][mode][g][j]/SCALE-released);counts[key]+=1
    return {key:totals[key]/counts[key] for key in counts}
