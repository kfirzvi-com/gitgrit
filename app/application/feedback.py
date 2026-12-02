"""Feedback and questions from the chat button: store, then tell the team.

Every superuser gets an email, and the team's Basecamp chat gets a line
(when team alerts are on). Replies go out by email, outside the app.
"""
from django.contrib.auth import get_user_model
from django.urls import reverse

from app.application.outbox import alert_team_later, send_later
from app.domain.models import FeedbackReport

HISTORY_SIZE = 20


def submit(user, tenant, body: str, context: dict) -> FeedbackReport:
    report = FeedbackReport.objects.create(
        user=user,
        user_email=user.email or "",
        tenant_slug=tenant.slug if tenant else "",
        body=body,
        context=context,
    )
    _tell_team(report, page=str(context.get("url") or ""))
    return report


def history(user):
    """The user's latest messages, oldest first, as the chat shows them."""
    latest = FeedbackReport.objects.filter(user=user).order_by("-created_at")[:HISTORY_SIZE]
    return list(reversed(latest))


def _tell_team(report: FeedbackReport, *, page: str) -> None:
    who = report.user_email or "someone"
    superusers = list(
        get_user_model()
        .objects.filter(is_superuser=True, is_active=True)
        .exclude(email="")
        .values_list("email", flat=True)
    )
    send_later(
        "feedback_received",
        superusers,
        {
            "email": report.user_email,
            "workspace": report.tenant_slug,
            "body": report.body,
            "page": page,
            "review_path": reverse("admin:app_feedbackreport_change", args=[report.pk]),
        },
    )
    where = f" ({report.tenant_slug})" if report.tenant_slug else ""
    alert_team_later(
        f"GitGrit feedback from {who}{where}",
        report.body + (f"\n\nPage: {page}" if page else ""),
    )
