"""Asking to join a workspace, and answering.

A signed-in person names a workspace owner by username or email; a request
goes to every workspace that person owns. The asker always hears the same
"request sent", whether or not anyone matched, so the form can't be used to
learn who has an account. The workspace's owners are emailed; an owner or
admin approves (choosing the role) or declines from the members panel, and
the asker is emailed the answer.
"""
import logging

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse

from app.application.event_bus import publish
from app.application.membership_service import add_member, actor_in, roster_of
from app.application.outbox import send_later
from app.domain import workspace_roles
from app.domain.events import JoinRequested
from app.domain.models import JoinRequest, Membership, Tenant

logger = logging.getLogger("app.access")

MAX_NOTE_LEN = 1000


def request_to_join(user, owner_identifier: str, note: str = "") -> int:
    """Ask to join each workspace owned by ``owner_identifier`` (a username or
    an email, any case). Returns how many requests were made, for logs and
    tests only: callers must not show it to the asker."""
    identifier = (owner_identifier or "").strip()
    note = (note or "").strip()[:MAX_NOTE_LEN]
    if not identifier:
        return 0
    owner = (
        get_user_model()
        .objects.filter(Q(email__iexact=identifier) | Q(username__iexact=identifier))
        .filter(is_active=True)
        .exclude(pk=user.pk)
        .first()
    )
    if owner is None:
        logger.info("join request from %s: no user matches %r", user.email, identifier)
        return 0
    workspaces = Tenant.objects.filter(
        memberships__user=owner, memberships__role=workspace_roles.OWNER
    ).exclude(memberships__user=user).distinct()

    made = 0
    for tenant in workspaces:
        try:
            with transaction.atomic():
                join_request = JoinRequest.objects.create(tenant=tenant, user=user, note=note)
        except IntegrityError:
            continue  # already waiting on this workspace
        made += 1
        _tell_owners(join_request)
        publish(JoinRequested(tenant_id=str(tenant.pk), user_id=str(user.pk), note=note))
    logger.info("join request from %s to %s: %d workspace(s)", user.email, identifier, made)
    return made


def pending_for_workspace(tenant: Tenant):
    return (
        JoinRequest.objects.filter(tenant=tenant, status=JoinRequest.Status.PENDING)
        .select_related("user")
        .order_by("created_at")
    )


def approve(join_request: JoinRequest, by, role: str) -> Membership:
    """Add the asker as ``role``. The workspace rules decide whether ``by``
    may give that role (``MembershipRuleError`` if not); nothing changes then."""
    with transaction.atomic():
        join_request.approve(by)
        join_request.save(update_fields=["status", "reviewed_by", "reviewed_at"])
        membership = add_member(join_request.tenant, join_request.user, role, by=by)
        _tell_asker(join_request, approved=True)
    return membership


def decline(join_request: JoinRequest, by) -> None:
    roster = roster_of(join_request.tenant)
    if not actor_in(roster, by).manages_members:
        raise PermissionError("Only owners and admins answer join requests.")
    with transaction.atomic():
        join_request.decline(by)
        join_request.save(update_fields=["status", "reviewed_by", "reviewed_at"])
        _tell_asker(join_request, approved=False)


def _tell_owners(join_request: JoinRequest) -> None:
    owners = list(
        Membership.objects.filter(
            tenant=join_request.tenant, role=workspace_roles.OWNER, user__is_active=True
        )
        .exclude(user__email="")
        .values_list("user__email", flat=True)
    )
    send_later(
        "join_requested",
        owners,
        {
            "email": join_request.user.email,
            "workspace": join_request.tenant.name,
            "note": join_request.note,
            "review_path": reverse("tenant_settings") + "#section-members",
        },
    )


def _tell_asker(join_request: JoinRequest, *, approved: bool) -> None:
    send_later(
        "join_answered",
        [join_request.user.email] if join_request.user.email else [],
        {
            "workspace": join_request.tenant.name,
            "approved": approved,
            "login_path": reverse("account_login"),
        },
    )
