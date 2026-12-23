"""Ward arrivals and probability of any subsequent movement in six decisions.

All online inputs are functions of the current observation, the feasible
reference action, frozen estimates and admission / movement history. The
reference action supplies ward context, not a counterfactual simulation.
"""
from collections import Counter
from functools import lru_cache
import json
from math import log1p
from pathlib import Path

import numpy as np

from evaluation import ZONE_NAMES
from multistage_forecast_v2 import _arrival_law
from placement_forecast import HORIZONS, WardDemandForecast

OUT = Path(__file__).resolve().parents[3] / "output/icu_transfer_risk_refinement"
MODEL_FILE = OUT / "prediction_model.json"
RISK_HORIZON = 6
PROB_SCALE = 10000
COUNT_FIELDS = tuple(prefix+"_"+key for prefix in
                     ("arrival_count", "adaptive_count", "static_count", "improved_count",
                      "recent_count", "finite_count", "median_count") for key in ("high","total"))
FEATURES = ("high", "score", "initial_high", "new", "log_age", "moves", "log_remaining_window",
            "survival", "log_survival", "log_survival_high", "tick", "burst", "log_waiting",
            "occupancy", "log_future", "beds", "pref_pressure_high", "pref_pressure",
            "pref_release", "pref_unmatched", "pref_competitors", "pref_urgent_competitors",
            "dest_pressure_high", "dest_pressure", "dest_release", "dest_unmatched",
            "dest_other_mismatches", "dest_urgent_mismatches", "pref_high_interaction",
            "dest_high_interaction", "dest_occupancy", "pref_occupancy",
            "log_projected_demand_pref", "log_projected_demand_dest",
            "urgency_x_dest_demand", "urgency_x_pref_demand",
            *("pref_"+g for g in ZONE_NAMES), *("dest_"+g for g in ZONE_NAMES))


@lru_cache(maxsize=8)
def _read_model(path, fingerprint):
    del fingerprint
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if tuple(data["features"]) != FEATURES or data["horizon"] != RISK_HORIZON:
        raise ValueError("Incompatible transfer risk predictor")
    return data


def _median(remaining, weights, p):
    """Smallest predictive median for an arrival-law mixture thinned by p."""
    if p <= 0:
        return 0
    if p >= 1:
        s = 0.
        for n,w in sorted(zip(remaining, weights)):
            s += w
            if s >= .5:
                return n
    mass = [w*(1-p)**n for n,w in zip(remaining,weights)]
    cdf = sum(mass)
    for k in range(max(remaining)):
        if cdf >= .5:
            return k
        factor = p / ((1-p)*(k+1))
        mass = [m*(n-k)*factor for m,n in zip(mass,remaining)]
        cdf += sum(mass)
    return max(remaining)


@lru_cache(maxsize=16)
def _interpolation(grid):
    idx = np.arange(66)
    hi = np.searchsorted(grid, idx, side="right").clip(1,len(grid)-1)
    knots = np.asarray(grid)
    w = ((idx-knots[hi-1]) / (knots[hi]-knots[hi-1])).clip(0,1)
    return hi, w


def _survival(rows, prev, admitted, tick, knots, horizons):
    """Batched clinical conditional survival and queue survival for visible rows."""
    if not rows:
        return {}, {}
    hi, w = _interpolation(tuple(knots))
    age = np.asarray([tick-admitted[r["pid"]] if r["pid"] in prev else 0 for r in rows])
    times = age[:,None] + np.array([0,*horizons,max(1,min(RISK_HORIZON,59-tick))])
    cdf = np.asarray([r["clinical_cdf"] for r in rows], dtype=float)
    def at(t):
        upper = hi[t]
        idx = np.arange(len(rows))[:,None]
        return (cdf[idx, upper-1]*(1-w[t]) + cdf[idx, upper]*w[t])
    v = at(times)
    base = 1-v[:, :1]
    s = np.divide(1-v[:,1:],base,out=np.zeros_like(v[:,1:]),where=base>0).clip(0,1)
    half = 1-at(np.array(horizons)//2)
    return ({r["pid"]:a for r,a in zip(rows,s.tolist())},
            {r["pid"]:a for r,a in zip(rows,half.tolist()) if r["pid"] not in prev})


class TransferRiskPredictor(WardDemandForecast):
    def __init__(self, forecast, *, fitted=None):
        # Forecast instances are shared by policies within one worker.
        if not hasattr(forecast,"transfer_demand_base"):
            forecast.transfer_demand_base = WardDemandForecast(forecast)
        self.__dict__.update(forecast.transfer_demand_base.__dict__)
        self.fit = fitted if fitted is not None else _read_model(MODEL_FILE,MODEL_FILE.stat().st_mtime_ns)
        self.recent = {(g,h):n for g,h,n in self.fit["recent_counts"]}
        self.nrecent = sum(self.recent.values())
        self.pooled = {k:(self.counts[k]+self.recent.get(k,0))/(self.total+self.nrecent)
                       for k in set(self.counts)|set(self.recent)}
        if "coef" in self.fit:
            self.coef = np.asarray(self.fit["coef"])
            self.intercept = self.fit["intercept"]

    def _demand(self, zones, arrivals, observed, horizons, variant):
        if variant not in ("improved","old"):
            raise ValueError("Unknown demand variant")
        if sum(observed.values()) != sum(arrivals):
            raise ValueError("Observed arrivals and ward history disagree")
        seen = sum(arrivals)
        rem, wt, period = _arrival_law(len(zones), self.model.design_mean,
                                      len(arrivals)-1,seen,max(horizons))
        remaining = sum(n*w for n,w in zip(rem,wt))
        increments = [p*remaining for p in period]
        portions = [sum(period[:h]) for h in horizons]
        counts = [remaining*p for p in portions]
        q = {k:{} for k in (*COUNT_FIELDS,"arrival_high","arrival_total")}
        # Weak depletion sensitivity only. The historical cohort size here is a
        # proxy, never the size or composition of the currently simulated pool.
        N = max(self.nrecent,seen+1)
        depleted = {k:max(0.,N*p-observed.get(k,0)) for k,p in self.pooled.items()}
        norm = sum(depleted.values())
        for g in sorted(set(zones.values())):
            high, low = (g,1),(g,0)
            def shares(k):
                static = self.counts[k]/self.total
                return (static,(30*static+observed.get(k,0))/(30+seen),
                        self.pooled.get(k,0.),self.recent.get(k,0)/self.nrecent,
                        .9*self.pooled.get(k,0.)+.1*depleted.get(k,0.)/max(1.,norm))
            probs = {}
            for name,ph,pl in zip(("static","adaptive","improved","recent","finite"),shares(high),shares(low)):
                probs[name] = (ph,pl)
                for kind,p in (("high",ph),("total",ph+pl)):
                    q[name+"_count_"+kind][g] = [round(1000*c*p) for c in counts]
            ph,pl = probs["improved"]
            for kind,p in (("high",ph),("total",ph+pl)):
                q["median_count_"+kind][g] = [1000*_median(rem,wt,p*r) for r in portions]
            active = "adaptive" if variant=="old" else "improved"
            ph,pl = probs[active]
            for kind in ("high","total"):
                q["arrival_count_"+kind][g] = q[active+"_count_"+kind][g]
            def occupied(key,p):
                surv = self.survival.get(key,(1.,)*7)
                return [sum(increments[j]*p*surv[h-j-1] for j in range(h)) for h in horizons]
            a,b = occupied(high,ph),occupied(low,pl)
            q["arrival_high"][g] = [round(1000*v) for v in a]
            q["arrival_total"][g] = [round(1000*(u+v)) for u,v in zip(a,b)]
        return q

    def features(self,rows,zones,prev,anchor,admitted,tick,arrivals,observed,knots,move_counts,
                 *, variant="improved", actual_only=False):
        horizons = tuple(h for h in HORIZONS if h<=59-tick)
        if not horizons:
            return None, [], []
        q = self._demand(zones,arrivals,observed,horizons,variant)
        cap = Counter(zones.values())
        by_id = {r["pid"]:r for r in rows}
        surv, half = _survival(rows,prev,admitted,tick,knots,horizons)
        survival = {p:[round(1000*x) for x in a[:-1]] for p,a in surv.items()}
        pending = [r for r in rows if r["pid"] not in prev]
        waiting = [r for r in pending if r["pid"] not in anchor]
        qh = sum(r["score"]>=4 for r in waiting)
        queue = {r["pid"]:[] for r in pending}
        for j in range(len(horizons)):
            slots = max(0.,len(zones)-sum(survival[p][j] for p in anchor)/1000)
            nh = qh + sum(v[j] for v in q["arrival_count_high"].values())/1000
            nt = len(waiting)+sum(v[j] for v in q["arrival_count_total"].values())/1000
            high_share = min(1.,slots/max(1.,nh))
            low_share = min(1.,max(0.,slots-nh)/max(1.,nt-nh))
            for r in pending:
                p = r["pid"]
                queue[p].append(round(1000*half[p][j]*(high_share if r["score"]>=4 else low_share)))
        q.update(horizons=list(horizons),weights=[h-(horizons[j-1] if j else 0) for j,h in enumerate(horizons)],
                 capacity=dict(cap), survival=survival,queue_demand=queue)
        wards = sorted(cap)
        blocked,occupied,unmatched,urgent,outsiders,urgent_out = (Counter() for _ in range(6))
        for p,b in anchor.items():
            g = zones[b]; r = by_id[p]; pref = r["zone"]
            blocked[g] += surv[p][-1]; occupied[g] += 1
            if g != pref:
                unmatched[pref] += 1; urgent[pref] += int(r["score"]>=4)
                outsiders[g] += 1; urgent_out[g] += int(r["score"]>=4)
        projected = Counter({g:q["arrival_total"][g][-1]/1000 for g in wards})
        projected_h = Counter({g:q["arrival_high"][g][-1]/1000 for g in wards})
        for r in waiting:
            v = queue[r["pid"]][-1]/1000
            projected[r["zone"]] += v
            if r["score"]>=4:
                projected_h[r["zone"]] += v
        ctx = {}
        for g in wards:
            free = cap[g]-blocked[g]
            ctx[g] = ((projected_h[g]-free)/cap[g],(projected[g]-free)/cap[g],
                      (occupied[g]-blocked[g])/cap[g],unmatched[g]/cap[g],
                      occupied[g]/cap[g],log1p(projected[g]),tuple(int(g==z) for z in ZONE_NAMES))
        common = (tick/60,int(tick<15),log1p(len(waiting)),len(anchor)/len(zones),
                  log1p(sum(projected.values())),len(zones)/80)
        keys, features = [], []
        for r in rows:
            p = r["pid"]; pref = r["zone"]
            if actual_only and p not in anchor:
                continue
            high = int(r["score"]>=4)
            age = tick-admitted[p] if p in prev else 0
            s = surv[p][-1]; logs = log1p(max(s,.001)-1)
            cf = (high,r["score"],int(r["initial_score"]>=4),int(p not in prev),
                  log1p(age),min(2,move_counts.get(p,0)),log1p(min(RISK_HORIZON,59-tick)),
                  s,logs,logs*high,*common)
            a = ctx[pref]
            for g in ((zones[anchor[p]],) if actual_only else wards):
                if g==pref:
                    continue
                b = ctx[g]
                keys.append((p,g))
                features.append((*cf,*a[:4],log1p(unmatched[pref]),log1p(urgent[pref]),
                                 *b[:4],log1p(outsiders[g]),log1p(urgent_out[g]),a[1]*high,b[1]*high,
                                 b[4],a[4],a[5],b[5],b[5]*high,a[5]*high,*a[6],*b[6]))
        return q, keys, features

    def score(self, features):
        if not len(features):
            return []
        raw = np.einsum("ij,j->i",np.asarray(features),self.coef)+self.intercept
        return np.rint(PROB_SCALE/(1+np.exp(-raw.clip(-25,25)))).astype(int).tolist()

    def project(self,rows,zones,prev,anchor,admitted,tick,arrivals,observed,knots,move_counts,
                *,variant="improved",actual_only=False):
        q,keys,features = self.features(rows,zones,prev,anchor,admitted,tick,arrivals,observed,
                                       knots,move_counts,variant=variant,actual_only=actual_only)
        if q is None:
            return None
        risk = {r["pid"]:{r["zone"]:0} for r in rows}
        for (p,g),value in zip(keys,self.score(features)):
            risk[p][g] = value
        q.update(risk=risk,baseline_risk=self.fit["baseline_risk"])
        return q


def prediction_record(q,zones,chosen):
    if q is None:
        return None
    return {k:q[k] for k in ("horizons",*COUNT_FIELDS,"baseline_risk")} | {
        "assigned_risk":{p:q["risk"][p][zones[b]] for p,b in chosen.items()}}


def risk_labels(trace):
    """Post hoc only. A discharge before a move is a negative in this window."""
    moves = [set()]
    for before,after in zip(trace,trace[1:]):
        a,b = before["assignment"],after["assignment"]
        moves.append({p for p in a.keys() & b.keys() if a[p]!=b[p]})
    return [set().union(*moves[t+1:t+1+RISK_HORIZON]) for t in range(len(trace))]


def evaluate_predictions(scenario, trace):
    """Return additive counts and losses. Pool these before computing rates."""
    labels = risk_labels(trace)
    patients,zones = scenario["patients"],scenario["zones"]
    events = Counter((r["arrival"],r["zone"],int(r["scores"][0]>=4))
                     for r in patients.values() if not r["incumbent"])
    totals = Counter()
    for t,step in enumerate(trace):
        rec = step["guard"]["transfer"]["forecast_evaluation"]
        if rec is None:
            if t!=len(trace)-1:
                raise ValueError("Missing nonterminal transfer forecast")
            continue
        for j,h in enumerate(rec["horizons"]):
            for g in sorted(set(zones.values())):
                hi = sum(events[u,g,1] for u in range(t+1,t+h+1))
                all_n = hi + sum(events[u,g,0] for u in range(t+1,t+h+1))
                totals["arrival_n"] += 1
                for k in COUNT_FIELDS:
                    err = rec[k][g][j]/1000 - (hi if k.endswith("_high") else all_n)
                    totals[k+"_ae"] += abs(err)
                    totals[k+"_se"] += err*err
        if set(rec["assigned_risk"])!=set(step["assignment"]):
            raise ValueError("Predicted assignment differs")
        for p,bed in step["assignment"].items():
            v = rec["assigned_risk"][p]/PROB_SCALE
            y = int(p in labels[t]); mismatch = zones[bed]!=patients[p]["zone"]
            if not mismatch and (v or y):
                raise ValueError("Matched patients must stay on the same bed")
            base = rec["baseline_risk"]/PROB_SCALE if mismatch else 0.
            groups = ["all"]
            if mismatch:
                groups.append("mismatch")
            if p in step["new"]:
                groups.append("new")
                if mismatch:
                    groups.append("new_mismatch")
            for group in groups:
                totals[group+"_n"] += 1
                totals[group+"_events"] += y
                totals[group+"_predicted"] += v
                totals[group+"_se"] += (v-y)**2
                totals[group+"_baseline_se"] += (base-y)**2
    return dict(totals)
