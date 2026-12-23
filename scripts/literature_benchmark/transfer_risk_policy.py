"""Causal rolling transfer-risk refinement of the proactive ICU policy."""
from collections import Counter
from dataclasses import dataclass
from time import perf_counter

from evaluation import check_assignment
from proactive_refinement_policy import ProactiveConfig, ProactivePolicy
from transfer_risk_forecast import prediction_record
from transfer_risk_solver import solve_transfer_risk


@dataclass(frozen=True)
class TransferConfig:
    use_risk: bool
    demand: str
    ordinary_credit_bp: int = 0
    max_deferrals: int = 3


RULES = {
    "swap_only": TransferConfig(False, "old"),
    "risk_old": TransferConfig(True, "old"),
    "risk_forecast": TransferConfig(True, "improved"),
    "risk_credit": TransferConfig(True, "improved", 25),
}


class TransferRiskPolicy(ProactivePolicy):
    def __init__(self, config, predictor, pressure, design, forecast, prior_forecast, seed, knots):
        super().__init__(ProactiveConfig(300, "placement", 4), pressure, design, forecast,
                         prior_forecast, seed, knots)
        self.transfer_config = config
        self.predictor = predictor
        self.observed = Counter()
        self.deferrals = Counter()
        self.spent_credit = 0
        self.first_credit_spent = 0
        self.ordinary_admitted = 0

    def decide(self, rows, zones, prev, M, admitted, tick, arrivals):
        start = perf_counter()
        cfg = self.transfer_config
        self.predictor.history_update(self.observed, rows, prev, tick)
        if sum(self.observed.values()) != sum(arrivals):
            raise AssertionError("Visible ward arrivals disagree with total arrivals")
        before = self.move_counts.copy()
        old_regret = self.total_regret
        anchor = super().decide(rows, zones, prev, M, admitted, tick, arrivals)
        g, stats = dict(self.last_audit), dict(self.last_stats)
        anchor_f = check_assignment(rows, zones, prev, M, anchor)
        allowance = min(g["locked_mismatch"], g["minimum_mismatch"]+g["allowance"]+int(cfg.ordinary_credit_bp>0),
                        g["minimum_mismatch"]+g["cumulative_limit"]-old_regret)
        lookup={r["pid"]:r for r in rows}
        self.ordinary_admitted+=sum(max(lookup[p]["score"],lookup[p]["initial_score"])<4 for p in anchor.keys()-prev.keys())
        limit = cfg.ordinary_credit_bp*self.occupancy["ordinary"]//10000
        credit = min(1, max(0, limit-self.spent_credit), max(0, allowance-anchor_f[4]))
        first_limit=self.ordinary_admitted//100 if cfg.ordinary_credit_bp else 0
        first_credit=min(credit,max(0,first_limit-self.first_credit_spent))
        projection = self.predictor.project(rows, zones, prev, anchor, admitted, tick, arrivals,
                                            self.observed, self.knots, before, variant=cfg.demand)
        chosen = anchor
        alt = None
        if projection is not None and anchor_f[4]+anchor_f[5] > 0:
            alt = solve_transfer_risk(rows, zones, prev, anchor, M, projection, self.knots,
                                      admitted, tick, self.deferrals, use_risk=cfg.use_risk,
                                      credit=credit, first_credit=first_credit, max_deferrals=cfg.max_deferrals)
            chosen = alt["assignment"]
            self.deferrals.update(alt["deferred"])
            self.spent_credit += len(alt["unpaired"])+alt["first_credit_used"]
            self.first_credit_spent += alt["first_credit_used"]
        f = check_assignment(rows, zones, prev, M, chosen)
        delta = max(0, f[4]-g["minimum_mismatch"])
        self.total_regret = old_regret+delta
        if (set(chosen) != set(anchor) or f[1] != anchor_f[1] or f[4] > allowance
                or self.total_regret > g["cumulative_limit"] or self.spent_credit > limit or self.first_credit_spent>first_limit
                or any(n > cfg.max_deferrals for n in self.deferrals.values())):
            raise AssertionError("Transfer risk policy exceeded the original quality ledger")
        self.move_counts = before
        self.move_counts.update(p for p, b in prev.items() if chosen[p] != b)
        audit = dict(anchor=anchor, alternate=alt, accepted=chosen != anchor,
                     credit_available=credit, credit_limit=limit, credit_spent=self.spent_credit,
                     first_credit_available=first_credit, first_credit_limit=first_limit, first_credit_spent=self.first_credit_spent,
                     allowance=allowance, prior_regret=old_regret,
                     forecast_evaluation=prediction_record(projection, zones, chosen))
        self.last_audit = {k: v for k, v in g.items() if k != "proactive"}
        self.last_audit.update(regret=delta, cumulative_regret=self.total_regret,
                               credit=self.total_occupied-100*self.total_regret,
                               transfer=audit, candidate_path="transfer_risk" if chosen != anchor else "transfer_anchor")
        self.last_stats = dict(stats, transfer_accepted=chosen != anchor,
                               total_seconds=perf_counter()-start)
        return chosen
