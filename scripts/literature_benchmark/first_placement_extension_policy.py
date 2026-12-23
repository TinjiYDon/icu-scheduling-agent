"""Second development round for initial placement, with the original safety tests.

Both policies preserve the existing incumbent assignments. They extend the
ordinary roster budget to the clinical witness cost plus 600. The optional
variant permits safe forecast batches without strict rollout gains only for a
certified improvement in initial placement or forecast ward shortage.
"""
from dataclasses import dataclass
from time import perf_counter

from clinical_los_policy import clinical_paths
from evaluation import check_assignment
from first_placement_policy import PlacementConfig, PlacementPolicy, forecast_accept, rollout_placement
from multistage_policy import safeguarded


@dataclass(frozen=True)
class ExtensionConfig(PlacementConfig):
    allow_neutral: bool = False


RULES = {
    "near600_confirm": ExtensionConfig("near", epsilon=600, confirm=True),
    "near600_shortage_confirm": ExtensionConfig("near", epsilon=600, confirm=True, allow_neutral=True),
}


def forecast_safe(base, alt):
    """All original forecast_accept safeguards, without its strict gain test."""
    eps = 1e-8
    groups = ("high", "lower", "protected", "ordinary")
    return (safeguarded(alt, base)
            and alt["ordinary_wait"] <= base["ordinary_wait"] + eps
            and alt["new_moves"] <= base["new_moves"] + eps
            and all(alt[g+"_moves"] <= base[g+"_moves"] + eps for g in groups)
            and all(alt[g+"_matching_rate"] >= base[g+"_matching_rate"] - .005 - eps for g in groups)
            and alt["first_high_rate"] >= base["first_high_rate"] - eps
            and alt["first_all_rate"] >= base["first_all_rate"] - .005 - eps)


def placement_gain(alt):
    base = alt["anchor"]
    return (alt["high_first_matches"] > base["high_first_matches"]
            or alt["first_matches"] > base["first_matches"]
            or alt["shortage"] < base["shortage"])


class ExtensionPolicy(PlacementPolicy):
    def decide(self, rows, zones, prev, M, admitted, tick, arrivals):
        cfg = self.placement_config
        if cfg not in RULES.values():
            raise ValueError("Expected one of the two near-roster confirmation policies")
        start = perf_counter()
        prior_regret, prior_low, prior_score = self.total_regret, self.total_low_admitted, self.total_score_loss
        chosen = super().decide(rows, zones, prev, M, admitted, tick, arrivals)
        trace = self.last_audit["placement"]
        alt = trace["alternate"]
        allowed = bool(cfg.allow_neutral and alt and alt["status"] == "OPTIMAL"
                       and alt["assignment"] != trace["anchor"] and placement_gain(alt))
        trace.update(forecast_neutral_allowed=allowed, forecast_neutral_used=False)
        # The inherited action has already gone through both strict batches if
        # the first passed. A failed safety test or an unresolved solve vetoes it.
        if (not allowed or trace["accepted"] or "forecast_unresolved" in trace
                or not forecast_safe(*trace["forecast_plan"])):
            return chosen

        guard = trace["default_guard"]
        anchor, plan = trace["anchor"], alt["assignment"]
        if chosen != anchor or any(plan[p] != anchor[p] for p in prev):
            raise AssertionError("Expected the unchanged near-roster incumbent assignment")
        # A safe but non-improving first batch stopped the original policy.
        # Evaluate exactly its missing independent validation batch, once.
        if trace["forecast_validation"] is None:
            seed = (self.seed*1000003 + tick*9176 + 479 + 40979293 + 1357913579) % 2**32
            horizon = trace["forecast_horizon"]
            try:
                paths = clinical_paths(rows, prev, admitted, tick, arrivals, horizon, 6, seed,
                                       self.forecast, self.knots, "clinical", beds=len(zones))
                trace["forecast_validation"] = [
                    rollout_placement(p, rows, zones, prev, M, admitted, tick, arrivals, paths,
                                      guard, prior_regret, prior_low, prior_score, self.pressure,
                                      self.design, self.prior_forecast) for p in (anchor, plan)]
            except RuntimeError as exc:
                message = str(exc)
                if not (("unresolved" in message.lower() or "uncertified" in message.lower())
                        and message.rsplit(":", 1)[-1].strip() in ("UNKNOWN", "FEASIBLE")):
                    raise
                trace["forecast_unresolved"] = message
                self.last_stats["total_seconds"] = perf_counter()-start
                return chosen
        if not forecast_safe(*trace["forecast_validation"]):
            self.last_stats["total_seconds"] = perf_counter()-start
            return chosen
        if all(forecast_accept(*trace[k]) for k in ("forecast_plan", "forecast_validation")):
            raise AssertionError("Strictly accepted decisions should have been retained")

        # Near-roster changes preserve all incumbent bed numbers, protected
        # identities and group sizes. Only the score, mismatch and prediction
        # ledgers depend on which ordinary admissions were selected.
        f = check_assignment(rows, zones, prev, M, plan)
        base_f = check_assignment(rows, zones, prev, M, anchor)
        delta = max(0, f[4]-guard["minimum_mismatch"])
        score = (guard["priority_optimum"]-f[1])//100
        self.total_regret = prior_regret+delta
        self.total_score_loss = prior_score+score
        if (f[4] > base_f[4] or f[5] != base_f[5] or f[1] < base_f[1]
                or not 0 <= score <= guard["raw_loss_score"] or delta > guard["allowance"]
                or self.total_regret > guard["cumulative_limit"]
                or self.total_score_loss > guard["cumulative_loss_limit"]):
            raise AssertionError("Extended first placement exceeded the original quality bounds")
        by_id = {r["pid"]: r for r in rows}
        exposure = sum(max(1, by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b], 0))
                       for p, b in plan.items() if zones[b] != by_id[p]["zone"])
        from placement_forecast import placement_release_prediction
        evaluation = trace["forecast_evaluation"]
        evaluation["release"] = placement_release_prediction(
            rows, zones, prev, plan, admitted, tick, self.knots, evaluation["horizons"])
        trace.update(accepted=True, forecast_rejected=False, forecast_neutral_used=True)
        self.last_audit.update(regret=delta, cumulative_regret=self.total_regret,
                               credit=self.total_occupied-100*self.total_regret,
                               raw_loss_score=score, total_score_loss=self.total_score_loss,
                               forecast_cost=exposure, candidate_path="first_placement")
        self.last_stats.update(placement_accepted=True, total_seconds=perf_counter()-start)
        return plan
