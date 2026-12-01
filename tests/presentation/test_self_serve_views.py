"""The no-workspace window (create / join) and answering join requests."""
from unittest import mock

import pytest
from django.test import TestCase, override_settings
from model_bakery import baker

from app.domain.models import JoinRequest, Membership


@pytest.mark.django_db
@override_settings(SIGNUP_MODE="open")
class TestNoWorkspaceWindow(TestCase):
    def setUp(self):
        self.user = baker.make("app.User", email="new@example.com")
        self.client.force_login(self.user)

    def test_offers_create_and_join(self):
        html = self.client.get("/no-workspace/").content.decode()
        assert "data-create-workspace" in html
        assert "data-request-join" in html

    def test_create_opens_the_new_workspace(self):
        response = self.client.post("/no-workspace/create/", {"name": "Acme"})

        assert response.status_code == 302 and response.url == "/dashboard/"
        membership = Membership.objects.get(user=self.user)
        assert membership.role == "owner"
        assert self.client.session["active_tenant_id"] == str(membership.tenant_id)

    @override_settings(SIGNUP_MODE="onboarding")
    def test_gated_signup_only_offers_join(self):
        html = self.client.get("/no-workspace/").content.decode()
        assert "data-create-workspace" not in html
        assert "data-request-join" in html
        self.client.post("/no-workspace/create/", {"name": "Acme"})
        assert not Membership.objects.exists()

    def test_join_answer_is_the_same_whether_or_not_anyone_matched(self):
        owner = baker.make("app.User", email="owner@example.com")
        tenant = baker.make("app.Tenant")
        baker.make("app.Membership", tenant=tenant, user=owner, role="owner")

        with mock.patch("app.tasks.send_email.defer"):
            hit = self.client.post("/no-workspace/join/", {"owner": "owner@example.com"}, follow=True)
            miss = self.client.post("/no-workspace/join/", {"owner": "ghost@example.com"}, follow=True)

        def flash(response):
            return [str(m) for m in response.context["messages"]][0].replace(
                "owner@example.com", "X"
            ).replace("ghost@example.com", "X")

        assert flash(hit) == flash(miss)
        assert JoinRequest.objects.filter(user=self.user, tenant=tenant).exists()
