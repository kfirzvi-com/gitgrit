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
    def test_gated_signup_can_create_a_workspace_too(self):
        html = self.client.get("/no-workspace/").content.decode()
        assert "data-create-workspace" in html
        assert "data-request-join" in html
        self.client.post("/no-workspace/create/", {"name": "Acme"})
        assert Membership.objects.get(user=self.user).role == "owner"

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


@pytest.mark.django_db
class TestAnsweringJoinRequests(TestCase):
    def setUp(self):
        self.owner = baker.make("app.User", email="owner@example.com")
        self.tenant = baker.make("app.Tenant", name="Acme")
        baker.make("app.Membership", tenant=self.tenant, user=self.owner, role="owner")
        self.asker = baker.make("app.User", email="new@example.com")
        self.request = baker.make(JoinRequest, tenant=self.tenant, user=self.asker)
        self.client.force_login(self.owner)

    def test_owner_sees_and_approves(self):
        html = self.client.get("/tenants/settings/").content.decode()
        assert 'data-join-request="new@example.com"' in html

        with mock.patch("app.tasks.send_email.defer"):
            self.client.post(f"/tenants/join-requests/{self.request.pk}/approve/", {"role": "member"})

        assert Membership.objects.get(tenant=self.tenant, user=self.asker).role == "member"

    def test_owner_declines(self):
        with mock.patch("app.tasks.send_email.defer"):
            self.client.post(f"/tenants/join-requests/{self.request.pk}/decline/")

        self.request.refresh_from_db()
        assert self.request.status == JoinRequest.Status.DECLINED

    def test_another_workspaces_request_is_not_found(self):
        other = baker.make("app.Tenant")
        foreign = baker.make(JoinRequest, tenant=other, user=self.asker)

        response = self.client.post(f"/tenants/join-requests/{foreign.pk}/decline/")

        assert response.status_code == 404
        foreign.refresh_from_db()
        assert foreign.is_pending

    def test_a_plain_member_cannot_decline(self):
        member = baker.make("app.User")
        baker.make("app.Membership", tenant=self.tenant, user=member, role="member")
        self.client.force_login(member)

        self.client.post(f"/tenants/join-requests/{self.request.pk}/decline/")

        self.request.refresh_from_db()
        assert self.request.is_pending


@pytest.mark.django_db
class TestFeedbackChat(TestCase):
    def test_history_shows_own_messages(self):
        user = baker.make("app.User")
        baker.make("app.FeedbackReport", user=user, body="my question")
        baker.make("app.FeedbackReport", body="not mine")
        self.client.force_login(user)

        html = self.client.get("/feedback/history/").content.decode()

        assert "my question" in html and "not mine" not in html

    def test_sending_answers_with_the_bubble(self):
        user = baker.make("app.User", email="dev@example.com")
        self.client.force_login(user)
        with mock.patch("app.tasks.send_email.defer"):
            html = self.client.post("/feedback/", {"body": "hello there"}).content.decode()

        assert "hello there" in html and "dev@example.com" in html


@pytest.mark.django_db
@override_settings(SIGNUP_MODE="open")
class TestCreateAccountButton(TestCase):
    def test_sign_in_page_offers_a_new_account(self):
        html = self.client.get("/accounts/login/").content.decode()
        assert "data-new-account" in html

    def test_new_account_form(self):
        html = self.client.get("/accounts/login/?new=1").content.decode()
        assert "Create your GitGrit account" in html
        assert 'name="new_account"' in html
        assert "data-new-account" not in html

    def test_new_account_signs_up_and_opens_the_welcome_window(self):
        response = self.client.post(
            "/accounts/login/",
            {"login": "fresh@example.com", "password": "a-long-passphrase-1", "new_account": "1"},
        )
        assert response.status_code == 302
        assert self.client.get("/dashboard/").url == "/no-workspace/"

    def test_new_account_with_a_taken_email_is_refused(self):
        user = baker.make("app.User", email="taken@example.com")
        user.set_password("a-long-passphrase-1")
        user.save()

        response = self.client.post(
            "/accounts/login/",
            {"login": "taken@example.com", "password": "whatever-123456", "new_account": "1"},
        )

        assert response.status_code == 200
        assert "already an account" in response.content.decode()


@pytest.mark.django_db
class TestDashboardFocusesTheChecklist(TestCase):
    def _dashboard(self, **project):
        owner = baker.make("app.User")
        tenant = baker.make("app.Tenant")
        baker.make("app.Membership", tenant=tenant, user=owner, role="owner")
        if project:
            baker.make("app.Project", tenant=tenant, **project)
        self.client.force_login(owner)
        return self.client.get("/dashboard/").content.decode()

    def test_new_workspace_scrolls_to_the_checklist(self):
        assert "data-preflight-focus" in self._dashboard()

    def test_workspace_with_projects_has_no_checklist_to_scroll_to(self):
        assert "data-preflight-focus" not in self._dashboard(name="api", webhook_id="")

    def test_the_scroll_note_is_not_shown_on_the_page(self):
        assert "bring the checklist" not in self._dashboard()
