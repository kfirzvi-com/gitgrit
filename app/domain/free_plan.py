"""The free plan's limits: the numbers on the pricing page.

Pure rules, no database. A workspace someone founds through self-serve
signup is held to them; workspaces made by a GitGrit admin, and those from
before limits existed, have none.
"""
from __future__ import annotations

from dataclasses import dataclass

# Share of the month's runs at which the workspace admins are warned.
WARN_AT_PERCENT = 80


@dataclass(frozen=True)
class PlanLimits:
    projects: int
    runs_per_month: int
    history_days: int

    def has_room_for_project(self, projects: int) -> bool:
        """``projects`` is how many the workspace holds now."""
        return projects < self.projects

    def runs_paused(self, used: int) -> bool:
        """New runs pause once the month's runs reach the limit."""
        return used >= self.runs_per_month

    def percent_reached(self, before: int, after: int) -> int | None:
        """The warning line (100 or ``WARN_AT_PERCENT``) the month's runs just
        crossed going from ``before`` to ``after``, or None."""
        for percent in (100, WARN_AT_PERCENT):
            line = -(-self.runs_per_month * percent // 100)  # round up
            if before < line <= after:
                return percent
        return None


FREE_PLAN = PlanLimits(projects=3, runs_per_month=3_000, history_days=14)
