"""Group-aware refinement of the clinical fixed-roster action.

Keep the original clinical action's roster, total physical transfers and total
mismatch count in each realized state. Protect both current-high patients and
the union of initial/current high patients; bound matching displacement to the
two corresponding lower groups by accrued patient-period budgets.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from time import perf_counter

from clinical_los_policy import ClinicalConfig, ClinicalRosterPolicy
from equity_roster_solver import solve_equity_roster
from evaluation import check_assignment


@dataclass(frozen=True)
class EquityConfig:
    match_budget_bp: int = 0
    high_penalty: int = 0
    lex_high: bool = False


class EquityPolicy(ClinicalRosterPolicy):
    def __init__(self, config, pressure, design, forecast, prior_forecast, seed, knots):
        super().__init__(ClinicalConfig(cost_horizon=48), pressure, design, forecast, prior_forecast, seed, knots)
        self.equity_config = config
        self.move_counts = Counter()
        self.lower_occupied = self.unprotected_occupied = 0
        self.lower_match_loss = self.unprotected_match_loss = 0

    def decide(self, rows, zones, prev, M, admitted, tick, arrivals):
        start = perf_counter()
        cfg = self.equity_config
        default = super().decide(rows, zones, prev, M, admitted, tick, arrivals)
        baseline_guard = dict(self.last_audit)
        baseline_stats = dict(self.last_stats)
        f = check_assignment(rows, zones, prev, M, default)
        by_id = {r["pid"]:r for r in rows}
        self.lower_occupied += sum(by_id[p]["score"] < 4 for p in default)
        self.unprotected_occupied += sum(max(by_id[p]["score"], by_id[p]["initial_score"]) < 4 for p in default)
        lower_limit = cfg.match_budget_bp*self.lower_occupied//10000
        unprotected_limit = cfg.match_budget_bp*self.unprotected_occupied//10000
        slack = min(1, lower_limit-self.lower_match_loss, unprotected_limit-self.unprotected_match_loss)
        if slack < 0:
            raise AssertionError("Group matching credits are negative")
        considered = f[4] > 0 and (f[5] > 0 or bool(set(default)-set(prev)))
        history = dict(considered=considered, accepted=False, default_assignment=None, alternate=None,
                       default_values=None, lower_occupied=self.lower_occupied,
                       unprotected_occupied=self.unprotected_occupied, lower_limit=lower_limit,
                       unprotected_limit=unprotected_limit, lower_loss_before=self.lower_match_loss,
                       unprotected_loss_before=self.unprotected_match_loss, match_slack=slack,
                       lower_loss_delta=0, unprotected_loss_delta=0, high_moves_delta=0,
                       protected_moves_delta=0, default_forecast_cost=baseline_guard["forecast_cost"],
                       default_path=baseline_guard["candidate_path"])
        chosen = default
        if considered:
            other = solve_equity_roster(rows,zones,prev,default,M,self.pressure,self.knots,admitted,tick,self.move_counts,
                                       match_mode="bounded" if slack else "exact", move_mode="cap",
                                       high_penalty=cfg.high_penalty,lex_high=cfg.lex_high,
                                       lower_match_slack=slack,high_move_slack=0)
            values = other["anchor"]
            a = other["assignment"]
            of = check_assignment(rows,zones,prev,M,a)
            if set(a)!=set(default) or of[1]!=f[1] or (of[4],of[5])!=(f[4],f[5]):
                raise AssertionError("Equity assignment changes the clinical roster or primary costs")
            if any(a[p]!=b for p,b in prev.items() if zones[b]==by_id[p]["zone"]):
                raise AssertionError("An already matched incumbent is moved")
            if any(zones[a[p]]!=by_id[p]["zone"] for p,b in default.items()
                   if zones[b]==by_id[p]["zone"] and max(by_id[p]["score"],by_id[p]["initial_score"])>=4):
                raise AssertionError("A protected matched patient loses the preferred ward")
            ld = other["high_matches"]-values["high_matches"]
            ud = other["protected_matches"]-values["protected_matches"]
            hm = other["high_moves"]-values["high_moves"]
            pm = other["protected_moves"]-values["protected_moves"]
            if not (0<=ld<=slack and 0<=ud<=slack and hm<=0 and pm<=0):
                raise AssertionError("Group matching or movement constraint exceeded")
            history.update(default_assignment=default,default_values=values,alternate=other)
            if tuple(other["objective"]) < tuple(values["objective"]):
                chosen=a
                self.lower_match_loss+=ld;self.unprotected_match_loss+=ud
                history.update(accepted=True,lower_loss_delta=ld,unprotected_loss_delta=ud,
                               high_moves_delta=hm,protected_moves_delta=pm)
            elif tuple(other["objective"]) > tuple(values["objective"]):
                raise AssertionError("Feasible anchor is better than the reported optimum")
        if self.lower_match_loss>lower_limit or self.unprotected_match_loss>unprotected_limit:
            raise AssertionError("Cumulative group mismatch tolerance exceeded")
        self.move_counts.update(p for p,b in prev.items() if chosen[p]!=b)
        history.update(lower_loss_after=self.lower_match_loss,unprotected_loss_after=self.unprotected_match_loss)
        exposure=sum(max(1,by_id[p]["remaining_est_steps"])*(100+self.pressure.get(zones[b],0))
                     for p,b in chosen.items() if by_id[p]["zone"]!=zones[b])
        self.last_audit=dict(baseline_guard,forecast_cost=exposure,
                             candidate_path="equity_face" if history["accepted"] else baseline_guard["candidate_path"],
                             equity=history)
        self.last_stats=dict(baseline_stats,equity_considered=considered,equity_accepted=history["accepted"],
                             equity_high_moves_delta=history["high_moves_delta"],total_seconds=perf_counter()-start)
        return chosen
