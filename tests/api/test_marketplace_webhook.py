"""GitHub Marketplace webhook: signed `marketplace_purchase` events are logged,
anything unsigned or wrongly signed is refused."""
import hashlib
import hmac
import json

from django.test import override_settings
from rest_framework.test import APITestCase

SECRET = "app-webhook-secret"

PURCHASE = {
    "action": "purchased",
    "effective_date": "2026-12-01T00:00:00+00:00",
    "sender": {"login": "octocat"},
    "marketplace_purchase": {
        "account": {"type": "Organization", "id": 18404719, "login": "octo-org"},
        "billing_cycle": "monthly",
        "unit_count": 1,
        "plan": {"id": 1, "name": "Free", "price_model": "FREE"},
    },
}


def _sig(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@override_settings(GITHUB_APP_WEBHOOK_SECRET=SECRET)
class TestGitHubMarketplaceWebhook(APITestCase):
    url = "/api/webhooks/github/marketplace/"

    def _post(self, payload, event="marketplace_purchase", secret=SECRET):
        body = json.dumps(payload).encode()
        headers = {"HTTP_X_GITHUB_EVENT": event}
        if secret is not None:
            headers["HTTP_X_HUB_SIGNATURE_256"] = _sig(secret, body)
        return self.client.post(
            self.url, data=body, content_type="application/json", **headers
        )

    def test_signed_purchase_is_accepted_and_logged(self):
        with self.assertLogs("app.marketplace", level="INFO") as logs:
            response = self._post(PURCHASE)

        self.assertEqual(response.status_code, 200)
        line = logs.output[0]
        self.assertIn("Marketplace purchased", line)
        self.assertIn("account=octo-org (Organization, id=18404719)", line)
        self.assertIn("plan='Free'", line)

    def test_cancelled_logs_the_action(self):
        payload = {**PURCHASE, "action": "cancelled"}
        with self.assertLogs("app.marketplace", level="INFO") as logs:
            response = self._post(payload)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Marketplace cancelled", logs.output[0])

    def test_ping_is_accepted(self):
        response = self._post({"zen": "Keep it logically awesome."}, event="ping")
        self.assertEqual(response.status_code, 200)

    def test_wrong_signature_is_refused(self):
        response = self._post(PURCHASE, secret="not-the-secret")
        self.assertEqual(response.status_code, 401)

    def test_missing_signature_is_refused(self):
        response = self._post(PURCHASE, secret=None)
        self.assertEqual(response.status_code, 401)

    @override_settings(GITHUB_APP_WEBHOOK_SECRET="")
    def test_refused_when_no_secret_is_configured(self):
        response = self._post(PURCHASE, secret="")
        self.assertEqual(response.status_code, 401)
