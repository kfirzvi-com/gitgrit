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

from app.application import feedback, join_requests
from app.application.workspace_service import (
    OwnWorkspaceRefused,
    can_create_own_workspace,
    create_own_workspace,
)
from app.domain.models import JoinRequest, Membership
from app.domain.workspace_roles import MembershipRuleError
from app.infrastructure import team_alerts

TOPIC = "arn:aws:sns:eu-north-1:123456789012:gitgrit-production-alarms"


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


@pytest.mark.django_db
class TestJoinRequests(TestCase):
    def setUp(self):
        self.owner = baker.make("app.User", email="owner@example.com", username="grace")
        self.tenant = _workspace_owned_by(self.owner)
        self.asker = baker.make("app.User", email="new@example.com")

    def test_by_email_any_case_and_owner_is_emailed(self):
        with _emails() as defer, self.captureOnCommitCallbacks(execute=True):
            made = join_requests.request_to_join(self.asker, "OWNER@example.com", "hi")

        assert made == 1
        request = JoinRequest.objects.get()
        assert (request.tenant, request.user, request.note) == (self.tenant, self.asker, "hi")
        kwargs = defer.call_args.kwargs
        assert kwargs["template"] == "join_requested"
        assert kwargs["to"] == ["owner@example.com"]

    def test_by_username(self):
        assert join_requests.request_to_join(self.asker, "Grace") == 1

    def test_goes_to_every_workspace_the_owner_owns(self):
        _workspace_owned_by(self.owner, "Second")
        assert join_requests.request_to_join(self.asker, "grace") == 2

    def test_unknown_owner_makes_nothing(self):
        assert join_requests.request_to_join(self.asker, "nobody@example.com") == 0
        assert not JoinRequest.objects.exists()

    def test_a_member_or_admin_is_not_an_owner(self):
        admin = baker.make("app.User", email="admin@example.com")
        baker.make("app.Membership", tenant=self.tenant, user=admin, role="admin")
        assert join_requests.request_to_join(self.asker, "admin@example.com") == 0

    def test_asking_twice_keeps_one_pending(self):
        join_requests.request_to_join(self.asker, "grace")
        assert join_requests.request_to_join(self.asker, "grace") == 0
        assert JoinRequest.objects.count() == 1

    def test_not_for_a_workspace_you_are_already_in(self):
        baker.make("app.Membership", tenant=self.tenant, user=self.asker, role="member")
        assert join_requests.request_to_join(self.asker, "grace") == 0

    def test_approve_adds_member_with_role_and_emails_asker(self):
        join_requests.request_to_join(self.asker, "grace")
        request = JoinRequest.objects.get()

        with _emails() as defer, self.captureOnCommitCallbacks(execute=True):
            join_requests.approve(request, self.owner, "admin")

        assert Membership.objects.get(tenant=self.tenant, user=self.asker).role == "admin"
        request.refresh_from_db()
        assert request.status == JoinRequest.Status.APPROVED
        kwargs = defer.call_args.kwargs
        assert kwargs["template"] == "join_answered"
        assert kwargs["context"]["approved"] is True

    def test_a_plain_member_cannot_approve(self):
        member = baker.make("app.User")
        baker.make("app.Membership", tenant=self.tenant, user=member, role="member")
        join_requests.request_to_join(self.asker, "grace")
        request = JoinRequest.objects.get()

        with pytest.raises(MembershipRuleError):
            join_requests.approve(request, member, "member")

        request.refresh_from_db()
        assert request.is_pending
        assert not Membership.objects.filter(user=self.asker).exists()

    def test_decline_emails_asker(self):
        join_requests.request_to_join(self.asker, "grace")
        request = JoinRequest.objects.get()

        with _emails() as defer, self.captureOnCommitCallbacks(execute=True):
            join_requests.decline(request, self.owner)

        request.refresh_from_db()
        assert request.status == JoinRequest.Status.DECLINED
        assert defer.call_args.kwargs["context"]["approved"] is False


@pytest.mark.django_db
class TestFeedbackAlerts(TestCase):
    def test_every_superuser_is_emailed(self):
        baker.make("app.User", is_superuser=True, email="boss@example.com")
        baker.make("app.User", is_superuser=True, email="")
        user = baker.make("app.User", email="dev@example.com")

        with _emails() as defer, self.captureOnCommitCallbacks(execute=True):
            feedback.submit(user, None, "How do I add GitLab?", {"url": "http://x/y"})

        kwargs = defer.call_args.kwargs
        assert kwargs["template"] == "feedback_received"
        assert kwargs["to"] == ["boss@example.com"]
        assert kwargs["context"]["body"] == "How do I add GitLab?"
        assert kwargs["context"]["page"] == "http://x/y"

    @override_settings(GITGRIT_ALERTS_SNS_TOPIC_ARN=TOPIC)
    def test_basecamp_line_is_queued_when_alerts_are_on(self):
        user = baker.make("app.User", email="dev@example.com")
        with _emails(), mock.patch("app.tasks.post_team_alert.defer") as alert, \
                self.captureOnCommitCallbacks(execute=True):
            feedback.submit(user, None, "Hello", {})

        kwargs = alert.call_args.kwargs
        assert kwargs["subject"] == "GitGrit feedback from dev@example.com"
        assert kwargs["message"] == "Hello"

    def test_no_basecamp_line_when_alerts_are_off(self):
        user = baker.make("app.User")
        with _emails(), mock.patch("app.tasks.post_team_alert.defer") as alert, \
                self.captureOnCommitCallbacks(execute=True):
            feedback.submit(user, None, "Hello", {})
        alert.assert_not_called()

    def test_history_is_the_users_own_oldest_first(self):
        user = baker.make("app.User")
        with _emails():
            first = feedback.submit(user, None, "one", {})
            second = feedback.submit(user, None, "two", {})
            feedback.submit(baker.make("app.User"), None, "someone else", {})

        assert feedback.history(user) == [first, second]


class TestTeamAlertPublish(TestCase):
    @override_settings(GITGRIT_ALERTS_SNS_TOPIC_ARN="")
    def test_off_without_a_topic(self):
        assert team_alerts.publish("s", "m") is False

    @override_settings(GITGRIT_ALERTS_SNS_TOPIC_ARN=TOPIC)
    def test_publishes_escaped_ascii_subject_in_the_topics_region(self):
        client = mock.Mock()
        with mock.patch("boto3.client", return_value=client) as make_client:
            assert team_alerts.publish("Feedback from zoë\nnew <b>", "<script>x</script>")

        make_client.assert_called_once_with("sns", region_name="eu-north-1")
        kwargs = client.publish.call_args.kwargs
        assert kwargs["TopicArn"] == TOPIC
        assert kwargs["Subject"] == "Feedback from zo? new &lt;b&gt;"
        assert kwargs["Message"] == "&lt;script&gt;x&lt;/script&gt;"
