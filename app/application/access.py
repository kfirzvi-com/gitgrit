"""Who gets into GitGrit: first-run setup, gated signup and its approval.

A deployment starts with no users and is claimed by whoever completes
first-run setup with the setup token; that person becomes the first superuser.
After that, ``settings.SIGNUP_MODE`` decides what a signup gets:

* ``open`` — straight in.
* ``approval`` — an inactive user and a pending ``AccessRequest``; superusers
  are emailed at once.
* ``onboarding`` — the same, but superusers are emailed only once the person
  has filled in the request-access form, so the email carries their answers.

Approving activates the user, puts them in a workspace the approver picks
(an existing one, or a new one for their company) and emails them. Nobody gets
a workspace of their own just for signing up — not even the first admin, who
creates workspaces from there.
"""
import hashlib
import hmac
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone

from app.application.membership_service import add_member
from app.application.outbox import send_later
from app.application.workspace_service import create_workspace
from app.domain.models import AccessRequest, Tenant

logger = logging.getLogger("app.access")

# Arbitrary, fixed key for the advisory lock that serialises first-run setup.
_SETUP_LOCK_KEY = 0x6717_5E70


class SetupAlreadyDone(Exception):
    """First-run setup was attempted on a deployment that already has users."""


# --- configuration ---------------------------------------------------------


def signup_is_gated() -> bool:
    return settings.SIGNUP_MODE != "open"


def onboarding_form_required() -> bool:
    return settings.SIGNUP_MODE == "onboarding"


# --- first run -------------------------------------------------------------


def setup_required() -> bool:
    return settings.FIRST_RUN_SETUP_ENABLED and not get_user_model().objects.exists()


def setup_token() -> str:
    """The token first-run setup asks for. Set explicitly via
    ``GITGRIT_SETUP_TOKEN``, or derived from ``SECRET_KEY`` so every worker
    process and every restart agree on it without storing anything."""
    if settings.GITGRIT_SETUP_TOKEN:
        return settings.GITGRIT_SETUP_TOKEN
    digest = hmac.new(
        settings.SECRET_KEY.encode(), b"gitgrit-first-run-setup", hashlib.sha256
    ).hexdigest()
    return digest[:24]


def setup_token_matches(candidate: str) -> bool:
    return hmac.compare_digest((candidate or "").strip(), setup_token())


def create_first_admin(email: str, password: str):
    """Create the first superuser (no workspace: they create the first one).

    Two people submitting setup at once must not both become admin, so the
    emptiness check and the insert run under one transaction-scoped advisory
    lock: the second caller waits, then sees a user and gets
    ``SetupAlreadyDone``.
    """
    from allauth.account.models import EmailAddress
    from allauth.account.adapter import get_adapter

    User = get_user_model()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_SETUP_LOCK_KEY])
        if User.objects.exists():
            raise SetupAlreadyDone()
        user = User(
            email=email, is_staff=True, is_superuser=True, superuser_granted_at=timezone.now()
        )
        get_adapter().populate_username(None, user)
        user.set_password(password)
        user.save()
        EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)
    logger.warning("first-run setup: superuser %s (%s) created", user.pk, email)
    return user


# --- password signup -------------------------------------------------------


def register_with_password(email: str, password: str):
    """Sign someone up from the email + password box on the sign-in page.

    On a gated deployment they arrive inactive with a pending request, like a
    provider signup, except that nothing has proven they own the address yet:
    the request stays out of superusers' sight until they follow the
    confirmation link (``confirm_access_request_email``). The caller sends that
    link; it needs the request to build it.
    """
    from allauth.account.adapter import get_adapter
    from allauth.account.models import EmailAddress

    with transaction.atomic():
        user = get_user_model()(email=email, is_active=not signup_is_gated())
        get_adapter().populate_username(None, user)
        user.set_password(password)
        user.save()
        EmailAddress.objects.create(user=user, email=email, primary=True, verified=False)
        if not user.is_active:
            open_access_request(user, email_confirmed=False)
    return user


# --- access requests -------------------------------------------------------


def open_access_request(user, *, email_confirmed: bool = True) -> AccessRequest:
    """Record a gated signup. ``user`` was just created inactive.
    ``email_confirmed`` is True when a provider vouched for the address."""
    access_request = AccessRequest(user=user)
    if email_confirmed:
        access_request.confirm_email()
    access_request.save()
    _let_in_if_ready(access_request)
    return access_request


def submit_access_request(access_request: AccessRequest, answers: dict) -> None:
    access_request.submit(answers)
    access_request.save(update_fields=["answers", "submitted_at"])
    _let_in_if_ready(access_request)


def confirm_access_request_email(user) -> AccessRequest | None:
    """``user`` followed their confirmation link: their request, if pending,
    is approved (``_let_in_if_ready``)."""
    access_request = AccessRequest.objects.filter(
        user=user, status=AccessRequest.Status.PENDING
    ).first()
    if access_request is None or not access_request.confirm_email():
        return access_request
    access_request.save(update_fields=["email_confirmed_at"])
    logger.info("access request %s: %s confirmed their email", access_request.pk, user.email)
    _let_in_if_ready(access_request)
    return access_request


def approve_access_request(
    access_request: AccessRequest,
    reviewer,
    *,
    role: str,
    workspace: Tenant | None = None,
    new_workspace_name: str = "",
) -> Tenant:
    """Let the person in, as ``role`` in ``workspace`` — or in a new workspace
    called ``new_workspace_name``. Exactly one of the two. The workspace rules
    (``app.domain.workspace_roles``) may still refuse the role; nothing is
    approved then."""
    if bool(workspace) == bool(new_workspace_name.strip()):
        raise ValueError("Pick an existing workspace or name a new one, not both.")

    with transaction.atomic():
        access_request.approve(reviewer)
        access_request.user.save(update_fields=["is_active"])
        access_request.save(update_fields=["status", "reviewed_by", "reviewed_at"])
        if workspace is None:
            workspace = create_workspace(
                new_workspace_name.strip(), access_request.user, by=reviewer, role=role
            )
        else:
            add_member(workspace, access_request.user, role, by=reviewer)
        send_later(
            "access_approved",
            [access_request.user.email],
            {
                "name": access_request.answers.get("name", ""),
                "workspace": workspace.name,
                "login_path": reverse("account_login"),
            },
        )
    logger.info(
        "access request %s for %s approved by %s into workspace %s as %s",
        access_request.pk,
        access_request.user.email,
        reviewer.pk,
        workspace.slug,
        role,
    )
    return workspace


def reject_access_request(access_request: AccessRequest, reviewer) -> None:
    with transaction.atomic():
        access_request.reject(reviewer)
        access_request.user.save(update_fields=["is_active"])
        access_request.save(update_fields=["status", "reviewed_by", "reviewed_at"])
    logger.info(
        "access request %s for %s rejected by %s",
        access_request.pk,
        access_request.user.email,
        reviewer.pk,
    )


def pending_access_request_count() -> int:
    return (
        AccessRequest.objects.reviewable()
        .filter(status=AccessRequest.Status.PENDING)
        .count()
    )


def _let_in_if_ready(access_request: AccessRequest) -> None:
    """No one approves signups: once the address is confirmed (by the link,
    or by a GitHub/GitLab/Google sign-in), the person is in. They start their
    own workspace on the free plan."""
    if not (access_request.is_pending and access_request.is_email_confirmed):
        return
    access_request.approve(None)
    access_request.user.save(update_fields=["is_active"])
    access_request.save(update_fields=["status", "reviewed_by", "reviewed_at"])
    logger.info("access request %s: %s is in", access_request.pk, access_request.user.email)

# --- new users -------------------------------------------------------------


def tell_superusers_about_new_user(user) -> None:
    """Email every superuser that ``user`` was just created, whatever the
    way in (email + password, a provider, an invitation). The new user is
    left out, so the first admin of a fresh deployment gets nothing."""
    superusers = list(
        get_user_model()
        .objects.filter(is_superuser=True, is_active=True)
        .exclude(email="")
        .exclude(pk=user.pk)
        .values_list("email", flat=True)
    )
    send_later(
        "new_user",
        superusers,
        {
            "email": user.email,
            "username": user.username,
            "name": user.get_full_name(),
            "active": user.is_active,
            "user_path": reverse("admin:app_user_change", args=[user.pk]),
        },
    )
