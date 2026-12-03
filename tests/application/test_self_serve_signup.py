"""Open signup: a new user founds their own workspace or asks to join one,
and the GitGrit team hears about every chat message.

- One workspace of their own per user; membership elsewhere is unlimited.
- A join request goes to every workspace the named owner owns; the asker
  can't tell whether anyone matched.
- Owners and admins approve (with a role) or decline; the asker is emailed.
- Feedback: every superuser is emailed and a Basecamp line is queued.
"""
from unittest import mock

import pytest
from django.test import TestCase, override_settings
from model_bakery import baker

from app.application.workspace_service import (
    OwnWorkspaceRefused,
    can_create_own_workspace,
    create_own_workspace,
)
from app.domain.models import Membership


def _emails():
    return mock.patch("app.tasks.send_email.defer")


def _workspace_owned_by(owner, name="Acme"):
    tenant = baker.make("app.Tenant", name=name, slug=name.lower())
    baker.make("app.Membership", tenant=tenant, user=owner, role="owner")
    return tenant


@pytest.mark.django_db
@override_settings(SIGNUP_MODE="open")
class TestOwnWorkspace(TestCase):
    def test_new_user_creates_one_and_owns_it(self):
        user = baker.make("app.User", email="ada@example.com")

        tenant = create_own_workspace(user, "  Analytical Engines  ")

        assert tenant.name == "Analytical Engines"
        assert Membership.objects.get(user=user, tenant=tenant).role == "owner"

    def test_only_one_owned_workspace(self):
        user = baker.make("app.User")
        create_own_workspace(user, "First")

        assert not can_create_own_workspace(user)
        with pytest.raises(OwnWorkspaceRefused):
            create_own_workspace(user, "Second")

    def test_being_a_member_elsewhere_does_not_count(self):
        user = baker.make("app.User")
        other = baker.make("app.Tenant")
        baker.make("app.Membership", tenant=other, user=user, role="member")

        assert can_create_own_workspace(user)

    def test_needs_a_name(self):
        with pytest.raises(OwnWorkspaceRefused):
            create_own_workspace(baker.make("app.User"), "   ")

    @override_settings(SIGNUP_MODE="onboarding")
    def test_not_offered_when_signup_is_gated(self):
        assert not can_create_own_workspace(baker.make("app.User"))
