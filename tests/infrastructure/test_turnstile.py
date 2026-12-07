import io
import json
from unittest import mock

from django.test import SimpleTestCase, override_settings

from app.infrastructure import turnstile


def _reply(body):
    resp = io.BytesIO(json.dumps(body).encode())
    return resp


@override_settings(TURNSTILE_SITE_KEY="site-key", TURNSTILE_SECRET_KEY="secret")
class TestVerify(SimpleTestCase):
    def test_empty_token_is_no_without_asking(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            assert turnstile.verify("") is False
        urlopen.assert_not_called()

    def test_cloudflare_success_is_yes(self):
        with mock.patch("urllib.request.urlopen", return_value=_reply({"success": True})) as urlopen:
            assert turnstile.verify("tok") is True
        sent = urlopen.call_args.kwargs["data"].decode()
        assert "secret=secret" in sent and "response=tok" in sent

    def test_cloudflare_failure_is_no(self):
        with mock.patch("urllib.request.urlopen", return_value=_reply({"success": False})):
            assert turnstile.verify("tok") is False

    def test_unreachable_cloudflare_is_no(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            assert turnstile.verify("tok") is False
