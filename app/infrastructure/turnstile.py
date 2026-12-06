"""Cloudflare Turnstile: proves a password signup came from a person.

On only when both keys are set (``TURNSTILE_SITE_KEY``,
``TURNSTILE_SECRET_KEY``), so a deployment without them signs up as before.
"""
import json
import logging
import urllib.parse
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def enabled() -> bool:
    return bool(settings.TURNSTILE_SITE_KEY and settings.TURNSTILE_SECRET_KEY)


def verify(token: str) -> bool:
    """Ask Cloudflare whether ``token`` (the form's ``cf-turnstile-response``)
    is good. A missing token or an unreachable Cloudflare counts as no."""
    if not token:
        return False
    data = urllib.parse.urlencode(
        {"secret": settings.TURNSTILE_SECRET_KEY, "response": token}
    ).encode()
    try:
        with urllib.request.urlopen(VERIFY_URL, data=data, timeout=10) as resp:
            return bool(json.load(resp).get("success"))
    except (OSError, ValueError):
        logger.warning("turnstile: siteverify failed", exc_info=True)
        return False
