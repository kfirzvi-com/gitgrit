"""The free plan's limits: the numbers on the pricing page.

Pure rules, no database. A workspace someone founds through self-serve
signup is held to them; workspaces made by a GitGrit admin, and those from
before limits existed, have none.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PlanLimits:
    projects: int
    runs_per_month: int
    history_days: int

    def has_room_for_project(self, projects: int) -> bool:
        """``projects`` is how many the workspace holds now."""
        return projects < self.projects


FREE_PLAN = PlanLimits(projects=3, runs_per_month=3_000, history_days=14)
