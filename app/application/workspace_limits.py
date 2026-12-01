"""The free plan's limits on a limited workspace (``Tenant.limited``): room for
one more project.

A workspace without limits passes every check. The numbers live in
``app.domain.free_plan``; this counts what the workspace holds and acts on
the answer.
"""
from __future__ import annotations

from app.domain.models import Project, Tenant


class PlanLimitReached(ValueError):
    """The workspace's free plan has no room for what was asked."""


def project_count(tenant: Tenant) -> int:
    """Projects that count toward the limit: all of them, archived or not."""
    return Project.objects.filter(tenant=tenant).count()


def check_room_for_project(tenant: Tenant) -> None:
    """Raise ``PlanLimitReached`` when a limited workspace can't add a project."""
    limits = tenant.plan_limits
    if limits and not limits.has_room_for_project(project_count(tenant)):
        raise PlanLimitReached(
            f"The free plan allows {limits.projects} projects. "
            "Delete a project to make room, or contact us to lift the limit."
        )
