"""Creating and deleting workspaces (``Tenant`` in code).

Superusers create workspaces (directly, or while approving an access
request). With open signup, a signed-in user may also found one of their own:
one workspace they own at a time (``can_create_own_workspace``); membership
in others is unlimited. Deleting one is for its owners and superusers, and is
permanent.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils.text import slugify

from app.application.event_bus import publish
from app.application.membership_service import actor_in, roster_of
from app.domain import workspace_roles
from app.domain.models import Membership, Project, Tenant
from app.infrastructure.platform_client import get_platform_client

logger = logging.getLogger("app.access")


def create_workspace(
    name: str, owner, *, by=None, role: str = workspace_roles.OWNER, limited: bool = False
) -> Tenant:
    """A new workspace with a unique slug derived from ``name``, founded by
    ``owner`` (the domain insists the founder is its owner). ``by`` is who
    set it up, when that's someone else; ``owner`` hears about it then.
    ``limited`` holds it to the free plan's limits (self-serve signup)."""
    base_slug = slugify(name) or "workspace"
    slug = base_slug
    counter = 1
    while Tenant.objects.filter(slug=slug).exists():
        slug = f"{base_slug}-{counter}"
        counter += 1
    with transaction.atomic():
        tenant = Tenant.objects.create(name=name, slug=slug, limited=limited)
        _, joined = workspace_roles.found(
            tenant.pk, owner.pk, role=role, by_user_id=by.pk if by else None,
            workspace_name=name,
        )
        Membership.objects.create(
            user=owner, tenant=tenant, role=joined.role, granted_by=by
        )
    if by is not None and by != owner:
        publish(joined)
    return tenant


class OwnWorkspaceRefused(Exception):
    """A user may not found a workspace of their own right now."""


def can_create_own_workspace(user) -> bool:
    """Open signup only, and only while ``user`` owns no workspace."""
    return (
        settings.SIGNUP_MODE == "open"
        and user.is_active
        and not Membership.objects.filter(
            user=user, role=workspace_roles.OWNER
        ).exists()
    )


def create_own_workspace(user, name: str) -> Tenant:
    """``user`` founds a workspace and becomes its owner. It is held to the
    free plan's limits. The user row is locked so two quick submits can't
    both pass the one-workspace check."""
    name = name.strip()
    if not name:
        raise OwnWorkspaceRefused("Give your workspace a name.")
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user.pk)
        if not can_create_own_workspace(user):
            raise OwnWorkspaceRefused("You already own a workspace.")
        tenant = create_workspace(name, user, limited=True)
    logger.info("self-serve: %s created workspace %s", user.email, tenant.slug)
    return tenant


def can_delete_workspace(user, tenant: Tenant) -> bool:
    roster = roster_of(tenant)
    return roster.can_delete_workspace(actor_in(roster, user))


def delete_workspace(tenant: Tenant, actor) -> None:
    """Delete ``tenant`` and everything in it. Irreversible.

    The database cascade removes the workspace's rows. What lives outside it
    is cleaned up first, best effort: each project's webhook on GitHub/GitLab,
    so the platform stops posting to a workspace that is gone. A webhook that
    can't be removed (revoked token, repo already deleted) is logged and
    skipped — it would only ever get 404s from us.
    """
    projects = (
        Project.objects.filter(tenant=tenant)
        .exclude(webhook_id="")
        .select_related("platform_connection")
    )
    for project in projects:
        try:
            client = get_platform_client(project.platform_connection)
            client.delete_webhook(project.external_id, project.webhook_id)
        except Exception:
            logger.exception(
                "workspace delete: could not remove webhook for project %s", project.pk
            )

    tenant_id, slug = tenant.pk, tenant.slug
    with transaction.atomic():
        tenant.delete()
    logger.warning(
        "workspace %s (%s) deleted by %s (%s)",
        slug,
        tenant_id,
        actor.pk,
        actor.email or actor.username,
    )
