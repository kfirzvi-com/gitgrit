"""The free plan's limits on a limited workspace (``Tenant.limited``): room for
one more project, whether new runs may start this month, the 80% and 100%
emails, and the nightly cleanup of results older than the plan's history.

A workspace without limits passes every check. The numbers live in
``app.domain.free_plan``; this counts what the workspace holds and acts on
the answer.
"""
from __future__ import annotations

from datetime import date, timedelta

from django.db.models import Sum
from django.urls import reverse
from django.utils import timezone

from app.application.outbox import send_later
from app.domain import workspace_roles
from app.domain.models import CommitCheck, Membership, Project, StandardExecution, Tenant, WorkspaceUsageDay
from app.domain.usage import BillingMonth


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


def runs_this_month(tenant: Tenant, *, today: date | None = None) -> int:
    """Standard runs the workspace queued this calendar month (UTC)."""
    first = BillingMonth.of(today or timezone.now().date()).first_day
    return (
        WorkspaceUsageDay.objects.filter(tenant=tenant, day__gte=first).aggregate(n=Sum("executions"))["n"] or 0
    )


def allow_runs(tenant: Tenant, count: int) -> bool:
    """May ``count`` new runs start? Always, without limits; on the free plan,
    not once the month's runs are used up. A batch that crosses 80% or 100%
    emails the workspace's owners and admins (once per line, unless two
    batches race across it together)."""
    limits = tenant.plan_limits
    if limits is None:
        return True
    used = runs_this_month(tenant)
    if limits.runs_paused(used):
        return False
    percent = limits.percent_reached(used, used + count)
    if percent:
        _tell_admins(tenant, percent)
    return True


def _restart_day() -> date:
    return BillingMonth.of(timezone.now().date()).next().first_day


def paused_message(tenant: Tenant) -> str:
    restart = _restart_day()
    return (
        f"Runs are paused: this workspace used the free plan's {tenant.plan_limits.runs_per_month:,} runs "
        f"for this month. They start again on {restart:%B} {restart.day}."
    )


def _tell_admins(tenant: Tenant, percent: int) -> None:
    emails = list(
        Membership.objects.filter(
            tenant=tenant,
            role__in=[workspace_roles.OWNER, workspace_roles.ADMIN],
            user__is_active=True,
        )
        .exclude(user__email="")
        .values_list("user__email", flat=True)
    )
    restart = _restart_day()
    send_later(
        "plan_runs_used",
        emails,
        {
            "workspace": tenant.name,
            "plan": "Free",
            "percent": percent,
            "limit": f"{tenant.plan_limits.runs_per_month:,}",
            "restart": f"{restart:%B} {restart.day}",
            "usage_path": reverse("tenant_settings") + "#section-usage",
        },
    )


# --- History ---------------------------------------------------------------------


def prune_history(*, now=None) -> int:
    """Delete each limited workspace's results older than the free plan's
    history, and return how many runs went. The newest run of every standard
    on every project and branch is always kept, and so is each branch's
    newest commit check, so a quiet project keeps its current results and
    grade. Workspaces without limits keep everything."""
    now = now or timezone.now()
    deleted = 0
    for tenant in Tenant.objects.filter(limited=True).only("pk", "limited"):
        cutoff = now - timedelta(days=tenant.plan_limits.history_days)
        deleted += _prune(tenant, cutoff)
    return deleted


def _prune(tenant: Tenant, cutoff) -> int:
    runs = StandardExecution.objects.filter(project__tenant=tenant)
    newest_runs = (
        runs.order_by("project_id", "standard_id", "ref", "-created_at")
        .distinct("project_id", "standard_id", "ref")
        .values("pk")
    )
    _, by_model = runs.filter(created_at__lt=cutoff).exclude(pk__in=newest_runs).delete()

    checks = CommitCheck.objects.filter(project__tenant=tenant)
    newest_checks = (
        checks.order_by("project_id", "branch", "-created_at").distinct("project_id", "branch").values("pk")
    )
    checks.filter(created_at__lt=cutoff, executions__isnull=True).exclude(pk__in=newest_checks).delete()
    return by_model.get(StandardExecution._meta.label, 0)
