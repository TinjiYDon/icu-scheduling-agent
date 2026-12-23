"""Value-equivalent forecast evaluation for the frozen place300_dyn4 model.

All real decisions and nonterminal simulated decisions retain the legacy
physical tie rule. Only synthetic leaves use the projected value.
"""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from random import Random
from time import perf_counter

from certified_policy import CertifiedPolicy, DecisionCache, FastPressure, bind
from clinical_los_policy import (clinical_admission_cost, clinical_paths, generate_candidates,
                                 _variants, cost_candidate, severe, legacy_waiting_cost)
from dual_waiting import improve
from evaluation import state_rows, check_assignment
from multistage_policy import (visible_features, one_period, mean_value, METRICS, rank_value,
                               safeguarded)
from multistage_policy_v2 import waiting_policy
from waiting_model import WaitingPolicy


def factory(events,terminal=False):
    cache = DecisionCache(events)
    def exact(*args):
        plan = improve(*args,terminal=terminal,counts=events)
        args[-1]["certificate"] = "leaf_solve" if terminal else "action_solve"
        return plan
    local = bind(DecisionCache.improve,certified_improve=exact)
    class Local(WaitingPolicy):
        solve = bind(WaitingPolicy.solve,_improve=local.__get__(cache),PressureGuardedPolicy=FastPressure)
        __call__ = solve
    return bind(waiting_policy,WaitingPolicy=Local)


def forecast_batch(job,design,forecast):
    """One forecast world, all alternatives. No cache crosses a world boundary."""
    (path,totals,choices,zones,previous,admitted,tick,M,arrivals,pressure,
     horizon,occupied,regret,low,loss) = job
    events = Counter()
    middle,leaf = factory(events),factory(events,True)
    observations = {}
    patients = path["patients"]
    results = []
    for initial,(plan,charge,new_low,score_loss) in zip(totals,choices):
        total = initial.copy()
        a = dict(admitted)
        a.update({p:tick for p in plan.keys()-previous.keys()})
        history = list(arrivals)
        policy = middle(pressure,occupied,regret+charge,low+new_low,loss+score_loss)
        for h in range(tick+1,tick+horizon+1):
            old = {p:b for p,b in plan.items() if a[p]+patients[p]["service_steps"]>h}
            # Given admissions and this world, the live and waiting identities,
            # arrival trace and observable features do not depend on bed IDs.
            key = h,frozenset(a.items())
            if key not in observations:
                rows = state_rows(path,h,old,a)
                visible_features(rows,patients,design,a,old,h)
                n = sum(r["arrival"]==h and r["pid"] not in old for r in rows)
                legacy_waiting_cost(rows,old,a,h,forecast,zones,history+[n])
                observations[key] = rows,n
            else:
                rows,n = observations[key]
                events["observation_reuse"] += 1
            history.append(n)
            if h==tick+horizon:
                policy = leaf(pressure,policy.total_occupied,policy.total_regret,
                              policy.total_low_admitted,policy.total_score_loss)
            plan = policy(rows,zones,old,M)
            value = one_period(rows,zones,old,plan,pressure)
            for k in METRICS[:-1]:
                total[k] += value[k]
            total["terminal_wait"] = value["terminal_wait"]
            if h<tick+horizon:
                a.update({p:h for p in plan.keys()-old.keys()})
        results.append(total)
    return results,events


def _init_worker(design,forecast):
    global _worker_inputs
    _worker_inputs = design,forecast


def _worker(job):
    return forecast_batch(job,*_worker_inputs)


class ForecastPool:
    """One persistent worker pool for an experiment with common forecast inputs."""
    def __init__(self,design,forecast,workers=4):
        self.design,self.forecast,self.workers = design,forecast,workers
        self.executor = ProcessPoolExecutor(workers,initializer=_init_worker,initargs=(design,forecast))

    def __enter__(self):
        return self

    def __exit__(self,*args):
        self.executor.shutdown(wait=True)


class DualPolicy(CertifiedPolicy):
    def __init__(self,*args,pool=None,verify_paths=False,**kwargs):
        super().__init__(*args,**kwargs)
        self.pool = pool
        if pool and (pool.design is not self.design or pool.forecast is not self.prior_forecast):
            raise ValueError("Forecast pool inputs differ from policy")
        self.verify_paths = verify_paths
        self._clinical = clinical_decide

    def decide(self,*args,**kwargs):
        self.root_factory = factory(self.certificates)
        try:
            return super().decide(*args,**kwargs)
        finally:
            self.root_factory = None

    def evaluate_paths(self,choices,guard,rows,zones,prev,admitted,tick,M,arrivals,cfg,worlds):
        totals = [one_period(rows,zones,prev,c["assignment"],self.pressure) for c in choices]
        compact = [(c["assignment"],c["regret"],c["n_low"],c["score_loss"]) for c in choices]
        jobs = [(path,totals,compact,zones,prev,admitted,tick,M,arrivals,self.pressure,
                 cfg.horizon,guard["cumulative_occupied"],self.total_regret,
                 self.total_low_admitted,self.total_score_loss) for path in worlds]
        if self.pool is None:
            answers = [forecast_batch(job,self.design,self.prior_forecast) for job in jobs]
        else:
            # map, not completion order: all reductions keep original order.
            answers = list(self.pool.executor.map(_worker,jobs))
        for results,events in answers:
            self.certificates.update(events)
        self.certificates["forecast_paths"] += len(choices)*len(worlds)
        if self.verify_paths:
            from multistage_policy_v2 import rollout
            for path,(values,_) in zip(worlds,answers):
                for c,actual in zip(choices,values):
                    ref = rollout(c,guard,rows,zones,prev,admitted,tick,M,self.pressure,
                                  self.design,path,cfg,self.total_regret,self.total_low_admitted,
                                  self.total_score_loss,self.prior_forecast,arrivals)
                    if actual!=ref:
                        raise AssertionError(f"Path metric difference: {actual} != {ref}")
        return [mean_value([results[i] for results,events in answers]) for i in range(len(choices))]


# Frozen ClinicalRosterPolicy.decide, with the waiting factory and path
# evaluation routed through this class. Keep candidate generation unchanged.
def clinical_decide(self, rows, zones, prev, M, admitted, tick, arrivals):
    start = perf_counter()
    cfg = replace(self.config, horizon=min(self.config.horizon, max(0, 59-tick)))
    seed = (self.seed*1000003+tick*9176+479)%2**32
    points, guard = generate_candidates(rows, zones, prev, M, self.pressure,
                                        self.total_occupied, self.total_regret, seed=seed, variants=0)
    reference = points[0]
    anchor_rows = [dict(r) for r in rows]
    if cfg.anchor == "prior":
        legacy_waiting_cost(anchor_rows, prev, admitted, tick, self.prior_forecast, zones, arrivals)
    else:
        clinical_admission_cost(anchor_rows, zones, prev, admitted, tick, arrivals, self.forecast,
                                self.knots, mode=cfg.anchor, horizon=cfg.cost_horizon,
                                age_weight=cfg.age_weight)
    anchor = cost_candidate(self.root_factory(self.pressure, self.total_occupied, self.total_regret,
                                           self.total_low_admitted, self.total_score_loss),
                            anchor_rows, zones, prev, M)
    roster = set(anchor["assignment"])
    newcomers = roster-set(prev)
    by_id = {r["pid"]:r for r in rows}
    severe_ref = {p for p in set(reference["assignment"])-set(prev) if severe(by_id[p])}
    if {p for p in newcomers if severe(by_id[p])} != severe_ref:
        raise AssertionError("Severe roster differs from reference")
    candidates = [anchor]
    seen = {tuple(sorted(anchor["assignment"].items()))}

    def add(plan, path, base):
        key = tuple(sorted(plan.items()))
        if key in seen:
            return
        f = check_assignment(rows, zones, prev, M, plan)
        if set(plan) != roster or f[1] != guard["priority_optimum"]-100*anchor["score_loss"]:
            raise AssertionError("Candidate changes the certified roster")
        if (f[5], f[4]) != (base["R"], base["D"]):
            raise AssertionError("Fixed-roster flow changes certified values")
        e = max(0, f[4]-guard["minimum_mismatch"])
        if e > guard["allowance"] or self.total_regret+e > guard["cumulative_limit"]:
            raise AssertionError("Mismatch budget exceeded")
        exposure = sum(max(1, by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b], 0))
                       for p,b in plan.items() if by_id[p]["zone"] != zones[b])
        candidates.append(dict(assignment=plan, R=f[5], D=f[4], H=exposure, regret=e, path=path,
                               score_loss=anchor["score_loss"], n_low=anchor["n_low"]))
        seen.add(key)

    if cfg.horizon and cfg.variants:
        rng = Random(seed)
        for point in points:
            if set(point["assignment"]) == roster:
                add(point["assignment"], "strict_fixed_roster", point)
                for plan in _variants(by_id, zones, prev, newcomers, newcomers, len(newcomers),
                                      point, cfg.variants, rng):
                    add(plan, "strict_fixed_roster_flow", point)
        for plan in _variants(by_id, zones, prev, newcomers, newcomers, len(newcomers),
                              anchor, cfg.variants, rng):
            add(plan, "anchor_fixed_roster_flow", anchor)

    def evaluate(choices, count, draw_seed):
        worlds = clinical_paths(rows, prev, admitted, tick, arrivals, cfg.horizon, count, draw_seed,
                                self.forecast, self.knots, cfg.forecast_mode, beds=len(zones))
        return self.evaluate_paths(choices,guard,rows,zones,prev,admitted,tick,M,arrivals,cfg,worlds)

    values = []
    confirmation = None
    proposed = selected = 0
    if len(candidates) > 1 and cfg.horizon:
        values = evaluate(candidates, cfg.samples, seed)
        best = rank_value(values[0], cfg)
        for i,v in enumerate(values[1:], 1):
            key = rank_value(v, cfg)
            if safeguarded(v, values[0]) and key < best:
                selected, best = i, key
        proposed = selected
        if proposed and cfg.validation_samples:
            confirmation = evaluate([anchor, candidates[proposed]], cfg.validation_samples,
                                    (seed+1357913579)%2**32)
            if not safeguarded(confirmation[1], confirmation[0]) or rank_value(confirmation[1], cfg) >= rank_value(confirmation[0], cfg):
                selected = 0
    c = candidates[selected]
    self.total_occupied = guard["cumulative_occupied"]
    self.total_regret += c["regret"]
    self.total_low_admitted += c["n_low"]
    self.total_score_loss += c["score_loss"]
    if self.total_regret > guard["cumulative_limit"] or self.total_score_loss > self.total_low_admitted*25//100:
        raise AssertionError("Cumulative budget exceeded")
    self.last_audit = dict(**guard, regret=c["regret"], cumulative_regret=self.total_regret,
                           forecast_cost=c["H"], ref_D=reference["D"], ref_R=reference["R"],
                           ref_regret=reference["regret"], credit=self.total_occupied-100*self.total_regret,
                           raw_loss_score=c["score_loss"], total_score_loss=self.total_score_loss,
                           n_low_ref=c["n_low"], total_low_admitted=self.total_low_admitted,
                           cumulative_loss_limit=self.total_low_admitted*25//100, flexible=True,
                           anchor_D=anchor["D"], anchor_R=anchor["R"], anchor_score_loss=anchor["score_loss"],
                           anchor_admissions=sorted(newcomers), anchor_audit=anchor["flex_audit"], candidate_path=c["path"])
    self.last_stats = dict(candidates=len(candidates), chosen=selected, proposed=proposed,
                           changed=c["assignment"] != anchor["assignment"],
                           changed_vs_strict=c["assignment"] != reference["assignment"],
                           budget_changed=c["regret"] != reference["regret"], forecast_evaluated=bool(values),
                           validation_checked=confirmation is not None,
                           validation_rejected=bool(proposed and not selected), effective_horizon=cfg.horizon,
                           expected_reference=values[0] if values else None,
                           expected_proposed=values[proposed] if values else None,
                           expected_chosen=values[selected] if values else None,
                           validation_reference=confirmation[0] if confirmation else None,
                           validation_candidate=confirmation[1] if confirmation else None,
                           duration_seconds=perf_counter()-start)
    return c["assignment"]

