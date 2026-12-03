"""Feedback: every superuser is emailed and a Basecamp line is queued."""
from unittest import mock

import pytest
from django.test import TestCase, override_settings
from model_bakery import baker

from app.application import feedback
from app.infrastructure import team_alerts

TOPIC = "arn:aws:sns:eu-north-1:123456789012:gitgrit-production-alarms"


def _emails():
    return mock.patch("app.tasks.send_email.defer")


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
