"""GitHub Marketplace webhook: plan changes for the Marketplace listing.

GitHub requires every Marketplace listing, free ones too, to receive
`marketplace_purchase` events (purchased, changed, cancelled, …). GitGrit
only offers a free plan, so there is nothing to bill or switch: each event is
verified and logged, so we can see who added or dropped the listing's plan.

The listing's webhook is set up on the listing page, apart from the App's own
webhook. Give it the same secret as the App webhook
(GITHUB_APP_WEBHOOK_SECRET), so no new secret is needed.
"""
from __future__ import annotations

import json
import logging

from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from app.infrastructure.webhook_signatures import verify_github_app_signature

logger = logging.getLogger("app.marketplace")


class GitHubMarketplaceWebhookView(APIView):
    authentication_classes: list = []
    permission_classes: list = []

    def post(self, request: Request) -> Response:
        # Read the raw body first: DRF parsers consume the stream.
        body = request.body
        if not verify_github_app_signature(
            body, request.headers.get("X-Hub-Signature-256")
        ):
            logger.warning("Marketplace webhook signature rejected.")
            return Response({"detail": "Invalid signature."}, status=401)

        event_name = request.headers.get("X-GitHub-Event", "")
        if event_name != "marketplace_purchase":
            # `ping` when the webhook is saved; anything else is not ours.
            return Response({"ok": True})

        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return Response({"detail": "Invalid JSON."}, status=400)
        if not isinstance(payload, dict):
            return Response({"detail": "Expected a JSON object."}, status=400)

        purchase = payload.get("marketplace_purchase") or {}
        account = purchase.get("account") or {}
        plan = purchase.get("plan") or {}
        previous_plan = (payload.get("previous_marketplace_purchase") or {}).get(
            "plan"
        ) or {}
        logger.info(
            "Marketplace %s: account=%s (%s, id=%s) plan=%r previous_plan=%r "
            "effective=%s by=%s",
            payload.get("action"),
            account.get("login"),
            account.get("type"),
            account.get("id"),
            plan.get("name"),
            previous_plan.get("name"),
            payload.get("effective_date"),
            (payload.get("sender") or {}).get("login"),
        )
        return Response({"ok": True})
