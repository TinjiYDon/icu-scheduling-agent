"""Exploratory extension of the frozen stable allocation model."""
from dataclasses import replace

from stability_model import GuardedPolicy


class PressureGuardedPolicy(GuardedPolicy):
    def __init__(self, config, pressure, mode):
        super().__init__(config, pressure)
        if mode not in ("pressure_queue", "pressure_90") or config.static_allowance is not None:
            raise ValueError("Invalid pressure protection configuration")
        self.mode = mode

    def solve(self, rows, zones, previous, max_moves):
        n = min(len(rows), len(zones))
        triggered = (len(rows)>len(zones) if self.mode=="pressure_queue" else 10*n>=9*len(zones))
        original = self.config
        if triggered:
            self.config = replace(original, static_allowance=0)
        try:
            assignment = super().solve(rows,zones,previous,max_moves)
        finally:
            self.config = original
        self.last_audit["pressure_protected"] = triggered
        if self.total_regret>self.last_audit["cumulative_limit"] or (triggered and self.last_audit["regret"]):
            raise AssertionError("Pressure protection or accumulated budget violated")
        return assignment

    __call__ = solve
