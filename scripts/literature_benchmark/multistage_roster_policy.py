"""Admission-locked improvement of the rolling allocation, with a visible-state anchor."""
from dataclasses import dataclass, replace
from random import Random
from time import perf_counter

from evaluation import check_assignment
from multistage_frontier import generate_candidates, _variants
from multistage_forecast_v2 import sample_paths
from multistage_policy import mean_value, rank_value, safeguarded
from multistage_policy_v2 import (cost_candidate, legacy_waiting_cost, rollout,
                                  waiting_policy, severe)
from multistage_admission_refinement import apply_admission_cost


@dataclass(frozen=True)
class RosterConfig:
    anchor: str = "prior"
    cost_horizon: int = 24
    age_weight: float = .10
    horizon: int = 3
    samples: int = 4
    validation_samples: int = 6
    variants: int = 4
    primary: str = "moves"
    flexible: bool = True


class RosterPolicy:
    def __init__(self, config, pressure, design, forecast, prior_forecast, seed):
        self.config = config
        self.pressure = pressure
        self.design = design
        self.forecast = forecast
        self.prior_forecast = prior_forecast
        self.seed = seed
        self.total_occupied = self.total_regret = self.total_low_admitted = self.total_score_loss = 0
        self.last_audit = {}
        self.last_stats = {}

    def decide(self, rows, zones, prev, M, admitted, tick, arrivals):
        start = perf_counter()
        cfg = replace(self.config, horizon=min(self.config.horizon, max(0, 59-tick)))
        seed = (self.seed*1000003+tick*9176+479)%2**32
        points, guard = generate_candidates(rows, zones, prev, M, self.pressure,
                                            self.total_occupied, self.total_regret, seed=seed, variants=0)
        ref = points[0]
        anchor_rows = [dict(r) for r in rows]
        if cfg.anchor == "prior":
            legacy_waiting_cost(anchor_rows, prev, admitted, tick, self.prior_forecast, zones, arrivals)
        elif cfg.anchor == "congestion":
            apply_admission_cost(anchor_rows, zones, prev, admitted, tick, arrivals, self.forecast,
                                 horizon=cfg.cost_horizon, age_weight=cfg.age_weight)
        else:
            raise ValueError("Unknown admission cost")
        anchor = cost_candidate(waiting_policy(self.pressure, self.total_occupied, self.total_regret,
                                                self.total_low_admitted, self.total_score_loss),
                                anchor_rows, zones, prev, M)
        by_id = {r["pid"]:r for r in rows}
        roster = set(anchor["assignment"])
        newcomers = roster-set(prev)
        ref_new = set(ref["assignment"])-set(prev)
        if {p for p in newcomers if severe(by_id[p])} != {p for p in ref_new if severe(by_id[p])}:
            raise AssertionError("Severe roster differs from reference")
        candidates = [anchor]
        seen = {tuple(sorted(anchor["assignment"].items()))}

        def add(plan, path, base):
            key = tuple(sorted(plan.items()))
            if key in seen:
                return
            f = check_assignment(rows, zones, prev, M, plan)
            if set(plan) != roster or f[1] != guard["priority_optimum"]-100*anchor["score_loss"]:
                raise AssertionError("Admission-locked candidate changes admissions")
            if (f[5], f[4]) != (base["R"], base["D"]):
                raise AssertionError("Fixed-roster flow leaves its certified cost face")
            e = max(0, f[4]-guard["minimum_mismatch"])
            if e > guard["allowance"] or self.total_regret+e > guard["cumulative_limit"]:
                raise AssertionError("Admission-locked candidate exceeds regret cap")
            h = sum(max(1, by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b], 0))
                    for p,b in plan.items() if by_id[p]["zone"] != zones[b])
            candidates.append(dict(assignment=plan, R=f[5], D=f[4], H=h, regret=e, path=path,
                                   score_loss=anchor["score_loss"], n_low=anchor["n_low"]))
            seen.add(key)

        # All admissions remain those of the exact waiting-oriented anchor.
        # Retain strict efficient points only when their admission roster agrees.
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
            paths = sample_paths(rows, prev, admitted, tick, arrivals, cfg.horizon, count, draw_seed,
                                 self.forecast, beds=len(zones))
            return [mean_value([rollout(c, guard, rows, zones, prev, admitted, tick, M,
                                        self.pressure, self.design, path, cfg, self.total_regret,
                                        self.total_low_admitted, self.total_score_loss,
                                        self.prior_forecast, arrivals) for path in paths]) for c in choices]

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
                if (not safeguarded(confirmation[1], confirmation[0]) or
                        rank_value(confirmation[1], cfg) >= rank_value(confirmation[0], cfg)):
                    selected = 0
        c = candidates[selected]
        self.total_occupied = guard["cumulative_occupied"]
        self.total_regret += c["regret"]
        self.total_low_admitted += c["n_low"]
        self.total_score_loss += c["score_loss"]
        if self.total_regret > guard["cumulative_limit"] or self.total_score_loss > self.total_low_admitted*25//100:
            raise AssertionError("Admission-locked cumulative budget exceeded")
        self.last_audit = dict(**guard, regret=c["regret"], cumulative_regret=self.total_regret,
                               forecast_cost=c["H"], ref_D=ref["D"], ref_R=ref["R"],
                               ref_regret=ref["regret"], credit=self.total_occupied-100*self.total_regret,
                               raw_loss_score=c["score_loss"], total_score_loss=self.total_score_loss,
                               n_low_ref=c["n_low"], total_low_admitted=self.total_low_admitted,
                               cumulative_loss_limit=self.total_low_admitted*25//100,
                               flexible=True, anchor_D=anchor["D"], anchor_R=anchor["R"],
                               anchor_score_loss=anchor["score_loss"], anchor_admissions=sorted(newcomers),
                               anchor_audit=anchor["flex_audit"], candidate_path=c["path"])
        self.last_stats = dict(candidates=len(candidates), chosen=selected, proposed=proposed,
                               changed=c["assignment"] != anchor["assignment"],
                               changed_vs_strict=c["assignment"] != ref["assignment"],
                               budget_changed=c["regret"] != ref["regret"], forecast_evaluated=bool(values),
                               validation_checked=confirmation is not None,
                               validation_rejected=bool(proposed and not selected), effective_horizon=cfg.horizon,
                               expected_reference=values[0] if values else None,
                               expected_proposed=values[proposed] if values else None,
                               expected_chosen=values[selected] if values else None,
                               validation_reference=confirmation[0] if confirmation else None,
                               validation_candidate=confirmation[1] if confirmation else None,
                               duration_seconds=perf_counter()-start)
        return c["assignment"]
