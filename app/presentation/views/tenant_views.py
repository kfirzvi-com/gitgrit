
from django.conf import settings
from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import escape
from django.views.decorators.http import require_POST
from django.views.generic import FormView, TemplateView
from django_htmx.http import HttpResponseClientRedirect, HttpResponseClientRefresh

from app.application import (
    invitations,
    join_requests,
    membership_service,
    project_management,
)
from app.application.errors import NotFoundError
from app.application.llm_providers import LLMProviderError, LLMProviderService
from app.application.usage import UsageReport
from app.application.workspace_service import (
    can_delete_workspace,
    create_workspace,
    delete_workspace,
)
from app.domain.score_representation import ScoreDisplay
from app.domain.usage import BillingMonth
from app.domain.workspace_roles import ROLE_LABELS, LastOwner, MembershipRuleError
from app.domain.models import (
    LLMBudget,
    APIToken,
    LLMProvider,
    LLMProviderType,
    LLMRole,
    Membership,
    Platform,
    PlatformConnection,
    Tenant,
    WorkspaceInvitation,
)
from app.infrastructure.platform_client import get_platform_client
from app.presentation.htmx import toast
from app.presentation.usage_section import UsageSection
from app.presentation.views.ai_budget_views import ai_budgets_context
from app.workspace_access import (
    enter_support_view,
    has_admin_membership,
    is_workspace_admin,
    leave_support_view,
    parse_tenant_id,
)

User = get_user_model()


@login_required
@require_POST
def switch_tenant(request):
    """Make ``tenant_id`` the active workspace.

    Members switch into their own workspaces. A superuser may also switch into
    any other workspace: that is the support view, timestamped in the session
    so the middleware trusts the id, and logged.
    """
    tenant_id = parse_tenant_id(request.POST.get("tenant_id"))
    membership = (
        Membership.objects.filter(user=request.user, tenant_id=tenant_id).first()
        if tenant_id
        else None
    )
    if membership:
        leave_support_view(request)
        request.session["active_tenant_id"] = str(membership.tenant_id)
    elif tenant_id and request.user.is_superuser:
        tenant = Tenant.objects.filter(id=tenant_id).first()
        if tenant:
            enter_support_view(request, tenant)
    if request.htmx:
        return HttpResponseClientRedirect(reverse("dashboard"))
    return redirect("dashboard")


@login_required
@require_POST
def leave_support_view_view(request):
    """The banner's "back to my workspace" button. Drops the support view; the
    middleware then lands the user in their own first workspace."""
    leave_support_view(request)
    if request.htmx:
        return HttpResponseClientRedirect(reverse("dashboard"))
    return redirect("dashboard")


@login_required
@require_POST
def leave_workspace(request):
    """Drop the user's own membership in the current workspace.

    The last remaining owner can't leave: the workspace would be orphaned.
    Members and admins can always leave.
    """
    tenant = request.tenant
    membership = (
        Membership.objects.filter(user=request.user, tenant=tenant).first()
        if tenant
        else None
    )
    if not membership:
        return redirect("dashboard")

    try:
        membership_service.remove_member(membership, request.user)
    except LastOwner:
        return _member_action_done(
            request,
            tenant,
            "You're the only owner of this workspace, so you can't leave it. "
            "Make another member an owner first.",
            "error",
        )

    # Leaving takes this page away, so this one is a real navigation.
    request.session.pop("active_tenant_id", None)
    messages.success(request, f'You left "{tenant.name}".')
    if request.htmx:
        return HttpResponseClientRedirect(reverse("dashboard"))
    return redirect("dashboard")


@login_required
@require_POST
def delete_workspace_view(request):
    """Delete the active workspace. Owners and superusers only, and only with
    the workspace's exact name typed back — the settings dialog asks for it,
    and it is checked again here so a stray or forged POST can't do it."""
    tenant = request.tenant
    if tenant is None:
        return redirect("dashboard")
    if not can_delete_workspace(request.user, tenant):
        raise PermissionDenied()
    if request.POST.get("confirm_name", "") != tenant.name:
        messages.error(
            request,
            "The name you typed doesn't match the workspace's, so nothing was deleted.",
        )
        return redirect(reverse("tenant_settings") + "#section-danger")

    name = tenant.name
    delete_workspace(tenant, request.user)
    request.session.pop("active_tenant_id", None)
    leave_support_view(request)
    messages.success(request, f'Workspace "{name}" was permanently deleted.')
    return redirect("dashboard")


def members_context(user, tenant):
    """The member list as ``user`` sees it: each row carries what they may
    do to it, as the workspace rules (``app.domain.workspace_roles``) say.
    The service asks the rules again when they act."""
    members = list(
        Membership.objects.filter(tenant=tenant)
        .select_related("user", "granted_by")
        .order_by("created_at")
    )
    roster = membership_service.roster_of(tenant, members)
    actor = membership_service.actor_in(roster, user)
    for m in members:
        m.last_owner = roster.is_last_owner(m.user_id)
        m.role_choices = [
            (r, ROLE_LABELS[r]) for r in roster.assignable_roles(actor, m.user_id)
        ]
        m.removable = m.user_id != user.pk and roster.can_remove(actor, m.user_id)
    own = roster.seat_of(user.pk)
    return {
        "members": members,
        "manages_members": actor.manages_members,
        "invite_roles": [(r, ROLE_LABELS[r]) for r in roster.assignable_roles(actor)],
        "invitations": [
            {
                "invitation": inv,
                "manageable": roster.can_manage_invitation(actor, inv.role),
                "role_label": ROLE_LABELS[inv.role],
                "expired": not inv.is_open(),
            }
            for inv in invitations.pending_for_workspace(tenant)
        ],
        "join_requests": (
            list(join_requests.pending_for_workspace(tenant))
            if actor.manages_members
            else []
        ),
        "can_leave": own is not None and not roster.is_last_owner(user.pk),
        "is_last_owner": roster.is_last_owner(user.pk),
    }


class CreateWorkspaceForm(forms.Form):
    name = forms.CharField(max_length=255)
    owner_email = forms.EmailField(
        error_messages={"required": "Every workspace needs an owner."}
    )

    def clean_owner_email(self):
        email = self.cleaned_data["owner_email"].strip()
        owner = User.objects.filter(email__iexact=email, is_active=True).first()
        if owner is None:
            raise forms.ValidationError(
                "No active user with that email. If they haven't been approved yet, "
                "approve their access request into a new workspace instead."
            )
        return owner


class CreateTenantView(LoginRequiredMixin, FormView):
    """Superusers only: workspaces are gated, like the people who join them.

    A workspace is never without an owner, so the superuser names one: any
    active user, themselves included. For a company that hasn't signed up yet,
    approving its first person into a new workspace does the same job. A
    superuser who isn't the owner is taken in through the support view."""

    form_class = CreateWorkspaceForm
    template_name = "pages/create_tenant.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.is_superuser:
            raise PermissionDenied()
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        # Right after first-run setup the admin is setting up their own team.
        if not Membership.objects.filter(user=self.request.user).exists():
            return {"owner_email": self.request.user.email}
        return {}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_emails"] = (
            User.objects.filter(is_active=True)
            .exclude(email="")
            .order_by("email")
            .values_list("email", flat=True)
        )
        return context

    def form_valid(self, form):
        owner = form.cleaned_data["owner_email"]
        tenant = create_workspace(
            form.cleaned_data["name"].strip(), owner, by=self.request.user
        )
        if owner == self.request.user:
            leave_support_view(self.request)
            self.request.session["active_tenant_id"] = str(tenant.id)
        else:
            enter_support_view(self.request, tenant)
        messages.success(
            self.request, f'Workspace "{tenant.name}" created, owned by {owner.email}.'
        )
        return redirect("dashboard")


class TenantSettingsView(LoginRequiredMixin, TemplateView):
    template_name = "pages/tenant_settings.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tenant = self.request.tenant
        if tenant:
            context.update(members_context(self.request.user, tenant))
            context["can_delete_workspace"] = can_delete_workspace(
                self.request.user, tenant
            )
            # The artifact connection holds no credentials and owns every
            # artifact project: nothing to edit, and removing it would delete them.
            context["connections"] = (
                PlatformConnection.objects.filter(tenant=tenant)
                .exclude(platform=Platform.ARTIFACT)
                .order_by("created_at")
            )
            context["platform_choices"] = Platform.git_choices()

            # LLM configuration
            llm_providers = list(
                LLMProvider.objects.filter(tenant=tenant).order_by("created_at")
            )
            context["llm_providers"] = llm_providers
            context["llm_provider_types"] = LLMProviderType.choices
            existing_roles = {
                r.name: r
                for r in LLMRole.objects.filter(tenant=tenant).select_related(
                    "provider"
                )
            }
            budgeted = set(
                LLMBudget.objects.filter(tenant=tenant).values_list("provider_id", "model")
            )
            context["llm_role_rows"] = [
                {
                    # Budgets are an allow-list: a role's model with none never runs.
                    "has_budget": value in existing_roles
                    and (existing_roles[value].provider_id, existing_roles[value].model) in budgeted,
                    "name": value,
                    "label": label,
                    "provider_id": (
                        str(existing_roles[value].provider_id)
                        if value in existing_roles
                        else ""
                    ),
                    "model": (
                        existing_roles[value].model if value in existing_roles else ""
                    ),
                }
                for value, label in LLMRole.Name.choices
            ]
            # provider id -> available models, consumed by the role dropdown JS
            context["llm_provider_models_map"] = {
                str(p.id): list(p.available_models or []) for p in llm_providers
            }

            context["is_admin"] = is_workspace_admin(self.request)
            context.update(ai_budgets_context(tenant, context["is_admin"]))
            context["tenant"] = self.request.tenant
            context["score_displays"] = list(ScoreDisplay)
            context["usage"] = UsageSection(UsageReport.for_workspace(tenant), tenant.plan_limits)
            if context["is_admin"]:
                context["workspace_tokens"] = APIToken.objects.filter(
                    kind=APIToken.Kind.WORKSPACE, tenant=tenant
                ).select_related("created_by")
                context["new_token_value"] = self.request.session.pop("new_token_value", None)
                context["new_token_name"] = self.request.session.pop("new_token_name", None)
            # Drives the minimal "Install GitHub App" entry point (Phase 2).
            context["github_app_enabled"] = settings.GITHUB_APP_ENABLED
        return context


@login_required
@require_POST
def invite_member(request):
    tenant = request.tenant
    if not tenant:
        return redirect("tenant_settings")

    email = request.POST.get("email", "").strip()
    role = request.POST.get("role", Membership.Role.MEMBER)
    try:
        forms.EmailField().clean(email)
        invitation = invitations.invite(tenant, email, role, by=request.user)
    except forms.ValidationError:
        return _member_action_done(
            request, tenant, "Enter a valid email address.", "error",
            invite_email=email, invite_role=role,
        )
    except MembershipRuleError as e:
        return _member_action_done(
            request, tenant, str(e), "error", invite_email=email, invite_role=role
        )
    return _member_action_done(
        request, tenant,
        f"Invitation sent to {invitation.email}. They join once they accept it.",
    )


@login_required
@require_POST
def resend_invitation(request, invitation_id):
    tenant = request.tenant
    invitation = get_object_or_404(
        WorkspaceInvitation, id=invitation_id, tenant=tenant, status=WorkspaceInvitation.Status.PENDING
    )
    try:
        invitations.resend(invitation, request.user)
    except MembershipRuleError as e:
        return _member_action_done(request, tenant, str(e), "error")
    return _member_action_done(request, tenant, f"Sent again to {invitation.email}, with a new link.")


@login_required
@require_POST
def revoke_invitation(request, invitation_id):
    tenant = request.tenant
    invitation = get_object_or_404(
        WorkspaceInvitation, id=invitation_id, tenant=tenant, status=WorkspaceInvitation.Status.PENDING
    )
    try:
        invitations.revoke(invitation, request.user)
    except MembershipRuleError as e:
        return _member_action_done(request, tenant, str(e), "error")
    return _member_action_done(request, tenant, f"Invitation for {invitation.email} withdrawn.")


@login_required
@require_POST
def remove_member(request, membership_id):
    tenant = request.tenant
    if not tenant:
        return redirect("tenant_settings")

    target = get_object_or_404(Membership, id=membership_id, tenant=tenant)
    try:
        membership_service.remove_member(target, request.user)
    except MembershipRuleError as e:
        return _member_action_done(request, tenant, str(e), "error")
    return _member_action_done(request, tenant, f"{target.user.email} removed.")


@login_required
@require_POST
def change_member_role(request, membership_id):
    tenant = request.tenant
    if not tenant:
        return redirect("tenant_settings")

    target = get_object_or_404(Membership, id=membership_id, tenant=tenant)
    old_role = target.role
    try:
        target = membership_service.change_role(
            target, request.POST.get("role", ""), request.user
        )
    except MembershipRuleError as e:
        return _member_action_done(request, tenant, str(e), "error")
    text = f"{target.user.email} is now {target.get_role_display().lower()}."
    if target.user_id == request.user.pk and target.role != old_role and request.htmx:
        # Your own role decides what the whole settings page lets you do, so
        # this is the one change that needs the page drawn again.
        messages.success(request, text)
        return HttpResponseClientRefresh()
    return _member_action_done(request, tenant, text)


def _member_action_done(request, tenant, text, level="success", **form_state):
    """Answer a member action. Over HTMX: the member panel drawn again in
    place, with ``text`` as a toast. Without JS: a flash message and back to
    the settings page."""
    if not request.htmx:
        getattr(messages, level)(request, text)
        return redirect(f"{reverse('tenant_settings')}#section-members")
    context = members_context(request.user, tenant)
    context.update(form_state, current_tenant=tenant)
    response = render(request, "components/members_panel.html", context)
    return toast(response, text, level)


@login_required
@require_POST
def add_connection(request):
    tenant = request.tenant
    if not tenant:
        messages.error(request, "No active workspace.")
        return redirect("tenant_settings")

    if not is_workspace_admin(request):
        messages.error(request, "You don't have permission to manage connections.")
        return redirect("tenant_settings")

    try:
        connection = project_management.add_token_connection(
            tenant,
            request.POST.get("platform", ""),
            request.POST.get("access_token", ""),
            display_name=request.POST.get("display_name", ""),
            base_url=request.POST.get("base_url", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("tenant_settings")
    # A new connection has nothing in it yet: go straight on to its repositories.
    messages.success(
        request, f'Connection "{connection.display_name}" added. Pick the repositories to add.'
    )
    return redirect("add_project_search", connection_id=connection.id)


@login_required
@require_POST
def edit_connection_token(request, connection_id):
    tenant = request.tenant
    if not tenant:
        messages.error(request, "No active workspace.")
        return _back(request)

    if not is_workspace_admin(request):
        messages.error(request, "You don't have permission to manage connections.")
        return _back(request)

    connection = get_object_or_404(PlatformConnection, id=connection_id, tenant=tenant)
    access_token = request.POST.get("access_token", "").strip()

    if not access_token:
        messages.error(request, "Access token is required.")
        return _back(request)

    connection.access_token = access_token
    connection.save(update_fields=["access_token"])
    messages.success(request, f'Token updated for "{connection.display_name}".')
    return _back(request)


@login_required
@require_POST
def reveal_connection_token(request, connection_id):
    """Return the decrypted access token for a real admin/owner member.

    The token is a secret and is deliberately never rendered into the settings
    page. The edit-token modal's "Show" control calls this endpoint so the
    token only crosses the wire on an explicit, authenticated, CSRF-protected
    request — never sitting in the page source.
    """
    from django.http import JsonResponse

    tenant = request.tenant
    if not tenant:
        return JsonResponse({"error": "No active workspace."}, status=400)

    # Deliberately not is_workspace_admin(): a superuser in the support view
    # never needs the partner's raw token, so the gate is a real membership.
    if not has_admin_membership(request):
        if getattr(request, "tenant_is_support_view", False):
            return JsonResponse(
                {"error": "Not available in support view."}, status=403
            )
        return JsonResponse(
            {"error": "You don't have permission to manage connections."},
            status=403,
        )

    connection = get_object_or_404(PlatformConnection, id=connection_id, tenant=tenant)
    return JsonResponse({"token": connection.access_token})


@login_required
@require_POST
def remove_connection(request, connection_id):
    tenant = request.tenant
    if not tenant:
        messages.error(request, "No active workspace.")
        return _back(request)

    if not is_workspace_admin(request):
        messages.error(request, "You don't have permission to manage connections.")
        return _back(request)

    connection = get_object_or_404(PlatformConnection, id=connection_id, tenant=tenant)
    name = connection.display_name
    connection.delete()
    messages.success(request, f'Connection "{name}" removed.')
    response = _back(request)
    if request.htmx:
        # A bare <tr> is dropped by the HTML parser; htmx reads OOB rows from a <template>.
        response.write(
            f'<template><tr id="conn-row-{connection_id}" hx-swap-oob="delete"></tr></template>'
        )
    return response


@login_required
@require_POST
def test_connection(request, connection_id):
    from django.http import HttpResponse

    tenant = request.tenant
    if not tenant:
        return HttpResponse('<span class="badge badge-error">No workspace</span>')

    connection = get_object_or_404(PlatformConnection, id=connection_id, tenant=tenant)
    try:
        client = get_platform_client(connection)
        if client.test_token():
            return HttpResponse('<span class="badge badge-success">Connected</span>')
        else:
            return HttpResponse(
                '<span class="badge badge-error">Invalid token</span>'
            )
    except Exception:
        return HttpResponse(
            '<span class="badge badge-error">Connection failed</span>'
        )


# --- LLM providers & roles -------------------------------------------------


def _require_workspace_admin(request):
    """Return (tenant, None) when the user may manage workspace settings, else
    (tenant, redirect) bouncing them back to settings with a message."""
    tenant = request.tenant
    if not tenant:
        messages.error(request, "No active workspace.")
        return None, redirect("tenant_settings")
    if not is_workspace_admin(request):
        messages.error(
            request, "You don't have permission to manage workspace settings."
        )
        return tenant, redirect("tenant_settings")
    return tenant, None


@login_required
@require_POST
def add_llm_provider(request):
    tenant, deny = _require_workspace_admin(request)
    if deny:
        return deny
    try:
        provider, reason = LLMProviderService.add(
            tenant,
            provider_type=request.POST.get("provider_type", ""),
            display_name=request.POST.get("display_name", ""),
            base_url=request.POST.get("base_url", ""),
            api_key=request.POST.get("api_key", ""),
        )
    except LLMProviderError as exc:
        messages.error(request, str(exc))
        return redirect("tenant_settings")

    models = provider.available_models
    if models:
        messages.success(
            request,
            f'Provider "{provider.display_name}" added — {len(models)} models '
            f"this key can use.",
        )
    else:
        why = f" The provider said: {reason}." if reason else ""
        messages.warning(
            request,
            f'Provider "{provider.display_name}" added, but no models this key can '
            f"use were found.{why} Add them manually via Edit.",
        )
    return redirect("tenant_settings")


@login_required
@require_POST
def edit_llm_provider(request, provider_id):
    tenant, deny = _require_workspace_admin(request)
    if deny:
        return deny

    provider = get_object_or_404(LLMProvider, id=provider_id, tenant=tenant)
    LLMProviderService.edit(
        provider,
        display_name=request.POST.get("display_name", ""),
        base_url=request.POST.get("base_url", ""),
        api_key=request.POST.get("api_key", ""),
        models=request.POST.get("models", ""),
    )
    messages.success(request, f'Provider "{provider.display_name}" updated.')
    return redirect("tenant_settings")


@login_required
@require_POST
def remove_llm_provider(request, provider_id):
    tenant, deny = _require_workspace_admin(request)
    if deny:
        return deny

    provider = get_object_or_404(LLMProvider, id=provider_id, tenant=tenant)
    name = provider.display_name
    LLMProviderService.remove(provider)
    messages.success(request, f'Provider "{name}" removed.')
    return redirect("tenant_settings")


@login_required
@require_POST
def test_llm_provider(request, provider_id):
    from django.http import HttpResponse

    tenant = request.tenant
    if not tenant:
        return HttpResponse('<span class="badge badge-error">No workspace</span>')

    provider = get_object_or_404(LLMProvider, id=provider_id, tenant=tenant)
    if LLMProviderService.test(provider):
        return HttpResponse('<span class="badge badge-success">Connected</span>')
    return HttpResponse('<span class="badge badge-error">Failed</span>')


@login_required
@require_POST
def fetch_llm_models(request, provider_id):
    from django.http import HttpResponse

    tenant = request.tenant
    if not tenant:
        return HttpResponse('<span class="badge badge-error">No workspace</span>')
    if not is_workspace_admin(request):
        return HttpResponse('<span class="badge badge-error">Forbidden</span>')

    provider = get_object_or_404(LLMProvider, id=provider_id, tenant=tenant)
    models, reason = LLMProviderService.refresh_models(provider)
    if models:
        return HttpResponse(
            f'<span class="badge badge-success">{len(models)} usable models — '
            f"reload to use</span>"
        )
    title = f' title="{escape(reason)}"' if reason else ""
    return HttpResponse(f'<span class="badge badge-warning"{title}>none found</span>')


@login_required
@require_POST
def set_score_display(request):
    """Set how the workspace shows commit scores (``ScoreDisplay``): letters
    or numbers. Admins only; answers in place with the setting and a toast."""
    tenant, deny = _require_workspace_admin(request)
    if deny:
        return deny
    choice = request.POST.get("score_display", "")
    if choice not in set(ScoreDisplay):
        response = render(request, "partials/score_display_setting.html", _score_display_context(tenant, True))
        return toast(response, "Pick letters or numbers.", "error")
    tenant.score_display = choice
    tenant.save(update_fields=["score_display", "updated_at"])
    response = render(request, "partials/score_display_setting.html", _score_display_context(tenant, True))
    return toast(response, f"Scores now show as {ScoreDisplay(choice).label.split(' (')[0].lower()}.")


@login_required
def workspace_usage(request):
    """The Usage section for another month (``?month=YYYY-MM``), swapped in
    place. Any member may read it, like the rest of the settings page."""
    if not request.tenant:
        return redirect("dashboard")
    month = BillingMonth.parse(request.GET.get("month", ""))
    report = UsageReport.for_workspace(request.tenant, month=month)
    return render(
        request, "partials/workspace_usage.html", {"usage": UsageSection(report, request.tenant.plan_limits)}
    )


def _score_display_context(tenant, is_admin) -> dict:
    return {"tenant": tenant, "score_displays": list(ScoreDisplay), "is_admin": is_admin}


def _messages_only(request):
    """An HTMX answer that leaves the page as it is and shows the queued
    messages in the page's message area."""
    response = render(request, "components/flash_messages.html", {"oob": True})
    response["HX-Reswap"] = "none"
    return response


def _back(request):
    """Back to settings: the messages only over HTMX, a redirect without JS."""
    return _messages_only(request) if request.htmx else redirect("tenant_settings")


def _llm_role_answer(request, tenant, role_name, *, provider_id="", model=""):
    """Answer a role save: over HTMX, the role row drawn again (with the page
    messages swapped out of band); without JS, back to the settings page."""
    if not request.htmx:
        return redirect("tenant_settings")
    context = {
        "role": {
            "name": role_name,
            "label": LLMRole.Name(role_name).label,
            "provider_id": provider_id,
            "model": model,
            # Budgets are an allow-list: a role's model with none never runs.
            "has_budget": bool(model)
            and LLMBudget.objects.filter(
                tenant=tenant, provider_id=provider_id, model=model
            ).exists(),
        },
        "llm_providers": LLMProvider.objects.filter(tenant=tenant).order_by("created_at"),
        "swap_messages": True,
    }
    return render(request, "partials/llm_role_form.html", context)


@login_required
@require_POST
def set_llm_role(request, role_name):
    tenant, deny = _require_workspace_admin(request)
    if deny:
        return _messages_only(request) if request.htmx else deny
    provider_id = request.POST.get("provider_id", "").strip()
    try:
        role = LLMProviderService.set_role(
            tenant,
            role_name,
            provider_id=provider_id,
            model=request.POST.get("model", ""),
        )
    except NotFoundError:
        raise Http404
    except LLMProviderError as exc:
        messages.error(request, str(exc))
        return _llm_role_answer(request, tenant, role_name, provider_id=provider_id)
    if role is None:
        messages.success(request, f'Cleared the "{role_name}" role.')
        return _llm_role_answer(request, tenant, role_name)
    messages.success(
        request, f'Role "{role_name}" set to {role.provider.display_name}/{role.model}.'
    )
    return _llm_role_answer(
        request, tenant, role_name, provider_id=provider_id, model=role.model
    )
