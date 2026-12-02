import json

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from app.application import feedback


MAX_BODY_LEN = 4000
MAX_CONTEXT_LEN = 8000


@login_required
@require_POST
def submit_feedback(request):
    body = (request.POST.get("body") or "").strip()
    if not body:
        return render(
            request,
            "partials/feedback_error.html",
            {"msg": "Please add a message."},
            status=400,
        )
    if len(body) > MAX_BODY_LEN:
        return render(
            request,
            "partials/feedback_error.html",
            {"msg": f"Too long (max {MAX_BODY_LEN} chars)."},
            status=400,
        )

    raw_context = (request.POST.get("context") or "").strip()
    if len(raw_context) > MAX_CONTEXT_LEN:
        return render(
            request,
            "partials/feedback_error.html",
            {"msg": f"Context block too large (max {MAX_CONTEXT_LEN} chars). Trim it and resend."},
            status=400,
        )
    if raw_context:
        try:
            context = json.loads(raw_context)
        except json.JSONDecodeError:
            return render(
                request,
                "partials/feedback_error.html",
                {"msg": "Context block is not valid JSON. Fix it or clear it and resend."},
                status=400,
            )
        if not isinstance(context, dict):
            return render(
                request,
                "partials/feedback_error.html",
                {"msg": "Context must be a JSON object."},
                status=400,
            )
    else:
        context = {}

    report = feedback.submit(request.user, getattr(request, "tenant", None), body, context)
    return render(request, "partials/feedback_sent.html", {"message": report})


@login_required
@require_GET
def feedback_history(request):
    """The chat's earlier messages, loaded when the window opens."""
    return render(
        request,
        "partials/feedback_history.html",
        {"chat_messages": feedback.history(request.user)},
    )
