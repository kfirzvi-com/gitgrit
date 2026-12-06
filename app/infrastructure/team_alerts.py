"""Post a line to the team's Basecamp chat, through the monitoring SNS topic.

infra's monitoring Lambda already turns every message on that topic into a
Basecamp chat line (subject in bold, message as preformatted text), so the
app only publishes; the VM's IAM role allows it and no secret is needed.
Off when ``GITGRIT_ALERTS_SNS_TOPIC_ARN`` is empty (local, tests, staging
until it's set).
"""
from __future__ import annotations

import html
import logging

from django.conf import settings

logger = logging.getLogger(__name__)

# SNS subjects: ASCII, no line breaks, at most 100 characters.
SUBJECT_MAX = 100
# SNS allows 256 KB; Basecamp lines are read by people.
MESSAGE_MAX = 4000


def publish(subject: str, message: str) -> bool:
    topic_arn = settings.GITGRIT_ALERTS_SNS_TOPIC_ARN
    if not topic_arn:
        return False
    import boto3

    # The Lambda drops the message into HTML as it is, so escape it here.
    clean_subject = html.escape(_ascii_line(subject))[:SUBJECT_MAX]
    clean_message = html.escape(message[:MESSAGE_MAX])
    region = topic_arn.split(":")[3]
    boto3.client("sns", region_name=region).publish(
        TopicArn=topic_arn, Subject=clean_subject, Message=clean_message
    )
    return True


def _ascii_line(text: str) -> str:
    one_line = " ".join(text.split())
    return one_line.encode("ascii", "replace").decode("ascii") or "GitGrit"
