"""Send every GitGrit email, filled with sample data, through the configured
mail backend: with Mailpit running locally (docker compose up -d), they all
land in http://localhost:8025 to look at."""
from django.conf import settings
from django.core.management.base import BaseCommand
from django.urls import reverse

from app.infrastructure.mailer import send_templated


def samples():
    """One sample context per email. Add yours when you add an email."""
    site = settings.SITE_URL.rstrip("/")
    return {
        "access_requested": {
            "email": "margaret@example.test",
            "answers": {
                "name": "Margaret Hamilton",
                "company": "Apollo Systems",
                "role": "Platform lead",
                "goals": "Enforce branch protection and CI checks across our 40 repositories.",
            },
            "review_path": reverse("admin_dashboard") + "#section-access-requests",
        },
        "access_approved": {
            "name": "Margaret Hamilton",
            "workspace": "Apollo Systems",
            "login_path": reverse("account_login"),
        },
        "join_requested": {
            "email": "grace@example.test",
            "workspace": "Apollo Systems",
            "note": "I'm on the platform team, Margaret asked me to join.",
            "review_path": reverse("tenant_settings") + "#section-members",
        },
        "join_answered": {
            "workspace": "Apollo Systems",
            "approved": True,
            "login_path": reverse("account_login"),
        },
        "feedback_received": {
            "email": "grace@example.test",
            "workspace": "apollo-systems",
            "body": "How do I run a standard on only one branch?",
            "page": f"{site}/dashboard/",
            "review_path": "/admin/app/feedbackreport/",
        },
        "plan_runs_used": {
            "workspace": "Apollo Systems",
            "plan": "Free",
            "percent": 80,
            "limit": "3,000",
            "restart": "January 1",
            "usage_path": reverse("tenant_settings") + "#section-usage",
        },
        "workspace_invitation": {
            "workspace": "Apollo Systems",
            "role": "member",
            "inviter_name": "Margaret Hamilton",
            "inviter_email": "margaret@example.test",
            "accept_path": "/invitations/sample-token/",
            "has_account": False,
            "expires": "29 October 2026",
        },
        # allauth's emails (app.presentation.auth_adapters.send_mail): their
        # links arrive absolute.
        "email_confirmation_signup": {
            "email": "margaret@example.test",
            "activate_url": f"{site}/accounts/confirm-email/sample-key/",
        },
        "email_confirmation": {
            "email": "margaret@example.test",
            "name": "Margaret Hamilton",
            "activate_url": f"{site}/accounts/confirm-email/sample-key/",
        },
        "password_reset_key": {
            "email": "margaret@example.test",
            "name": "Margaret Hamilton",
            "password_reset_url": f"{site}/accounts/password/reset/key/sample-key/",
        },
        "unknown_account": {
            "email": "nobody@example.test",
            "signup_url": f"{site}/accounts/login/",
        },
    }


class Command(BaseCommand):
    help = "Send a sample of every email to --to (default preview@example.test)."

    def add_arguments(self, parser):
        parser.add_argument("--to", default="preview@example.test")

    def handle(self, *args, to, **options):
        for template, context in samples().items():
            send_templated(template, [to], context)
            self.stdout.write(f"sent {template}")
