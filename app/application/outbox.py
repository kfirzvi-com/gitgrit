"""Queue an email (``send_email``) or a team chat line (``post_team_alert``)
for the worker, on the notifications queue.

Every email GitGrit sends goes through here, ours and allauth's alike, so
they all render on the shared branded layout (app.infrastructure.mailer) and
none is sent from inside a web request. The context must be JSON: it is
stored with the job.
"""
from django.db import transaction


def send_later(template: str, to: list[str], context: dict) -> None:
    """Queue the email once the surrounding transaction commits, so a rolled
    back change never tells anyone about it."""
    if not to:
        return
    from app.tasks import send_email

    transaction.on_commit(
        lambda: send_email.defer(template=template, to=list(to), context=context)
    )


def alert_team_later(subject: str, message: str) -> None:
    """Queue a line for the team's Basecamp chat (``post_team_alert``), after
    commit like ``send_later``. Skipped when team alerts are off."""
    from django.conf import settings

    if not settings.GITGRIT_ALERTS_SNS_TOPIC_ARN:
        return
    from app.tasks import post_team_alert

    transaction.on_commit(
        lambda: post_team_alert.defer(subject=subject, message=message)
    )
