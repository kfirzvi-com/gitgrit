"""The no-workspace window (create / join) and answering join requests."""

import pytest
from django.test import TestCase, override_settings
from model_bakery import baker

from app.domain.models import Membership


@pytest.mark.django_db
@override_settings(SIGNUP_MODE="open")
class TestNoWorkspaceWindow(TestCase):
    def setUp(self):
        self.user = baker.make("app.User", email="new@example.com")
        self.client.force_login(self.user)

    def test_create_opens_the_new_workspace(self):
        response = self.client.post("/no-workspace/create/", {"name": "Acme"})

        assert response.status_code == 302 and response.url == "/dashboard/"
        membership = Membership.objects.get(user=self.user)
        assert membership.role == "owner"
        assert self.client.session["active_tenant_id"] == str(membership.tenant_id)
