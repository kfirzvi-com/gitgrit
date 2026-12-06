"""Getting into a workspace on your own: found one, or ask to join one.

The no-workspace page offers both to a signed-in user with no workspace
(one owned workspace each: ``create_own_workspace``). Owners and admins answer
join requests from the members panel in workspace settings.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from app.application import join_requests
from app.application.workspace_service import OwnWorkspaceRefused, create_own_workspace
from app.domain.models import JoinRequest
from app.domain.workspace_roles import ROLES, MembershipRuleError
from app.presentation.views.tenant_views import _member_action_done
from app.workspace_access import ACTIVE_TENANT_KEY

MAX_WORKSPACE_NAME = 255


@login_required
@require_POST
def create_own_workspace_view(request):
    name = (request.POST.get("name") or "")[:MAX_WORKSPACE_NAME]
    try:
        tenant = create_own_workspace(request.user, name)
    except OwnWorkspaceRefused as e:
        messages.error(request, str(e))
        return redirect("no_workspace")
    request.session[ACTIVE_TENANT_KEY] = str(tenant.id)
    messages.success(request, f'Workspace "{tenant.name}" is ready. Connect a repository to start.')
    return redirect("dashboard")


@login_required
@require_POST
def request_join_view(request):
    identifier = (request.POST.get("owner") or "").strip()
    if not identifier:
        messages.error(request, "Type the workspace owner's username or email.")
        return redirect("no_workspace")
    join_requests.request_to_join(request.user, identifier, request.POST.get("note", ""))
    # Same answer whether or not anyone matched: see app.application.join_requests.
    messages.success(
        request,
        f"Request sent. If {identifier} owns a workspace, they'll get an email, "
        "and we'll email you when they answer.",
    )
    return redirect("no_workspace")


def _pending(request, pk) -> JoinRequest:
    return get_object_or_404(
        JoinRequest, pk=pk, tenant=request.tenant, status=JoinRequest.Status.PENDING
    )


@login_required
@require_POST
def approve_join_request(request, pk):
    tenant = request.tenant
    join_request = _pending(request, pk)
    role = request.POST.get("role", "member")
    if role not in ROLES:
        return _member_action_done(request, tenant, "Pick a role.", "error")
    try:
        join_requests.approve(join_request, request.user, role)
    except MembershipRuleError as e:
        return _member_action_done(request, tenant, str(e), "error")
    return _member_action_done(request, tenant, f"{join_request.user.email} joined.")


@login_required
@require_POST
def decline_join_request(request, pk):
    tenant = request.tenant
    join_request = _pending(request, pk)
    try:
        join_requests.decline(join_request, request.user)
    except PermissionError as e:
        return _member_action_done(request, tenant, str(e), "error")
    return _member_action_done(request, tenant, f"Declined {join_request.user.email}.")
