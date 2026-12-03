import hashlib
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone

from app.domain import importance as importance_domain
from app.domain import schedules
from app.domain.delivery import (
    DeploymentEvent,
    LeadTimeStart,
    DeploymentStrategy,
    PendingCommits,
    ProductionEnvironment,
    PullRequestFacts,
    PullRequestState,
)
from app.domain.delivery import ShippedCommit as ShippedCommitFacts
from app.domain.ai_usage import BudgetLevel, BudgetPeriod, TokenBudget, TokenCount, UsageCategory
from app.domain.scoring import StandardRunResult, StandardRunStatus
from app.domain.scoring.commit_score_outcome import CommitScoreOutcome
from app.domain.score_representation import ScoreDisplay
from app.domain.usage import DayUsage, ExecutionSlice
from app.domain.notifications import BODY_MAX, Kind, Severity, plain_reason
from app.domain.free_plan import FREE_PLAN
from app.domain.projects import ProjectKind, RootPath, SuggestedProject
from app.domain.user_time_zone import UnknownTimeZone, UserTimeZone
from app.infrastructure.model_fields import EncryptedCharField


def validate_time_zone(value: str) -> None:
    """Only a known time zone name is saved, whoever writes it (forms,
    admin, full_clean); empty means not chosen yet."""
    try:
        UserTimeZone.parse(value)
    except UnknownTimeZone as error:
        raise ValidationError(str(error)) from error


class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    avatar_url = models.URLField(max_length=2048, blank=True, default="")
    # Who made this account a superuser, and when (app.domain.superusers).
    # Empty for superusers from before it was recorded, and for everyone else.
    superuser_granted_by = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    superuser_granted_at = models.DateTimeField(null=True, blank=True)
    # The IANA name of the user's time zone; empty until they choose
    # (app.domain.user_time_zone). The database default keeps inserts from
    # branches without this field working on a shared database.
    time_zone = models.CharField(
        max_length=64, blank=True, default="", db_default="", validators=[validate_time_zone]
    )
    # When the user was asked for their time zone (once); empty until then.
    time_zone_asked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "users"
        constraints = [
            # One account per email address, in any casing
            # (app.application.new_accounts). Accounts without one are exempt.
            models.UniqueConstraint(
                Lower("email"),
                name="users_email_ci_unique",
                condition=~models.Q(email=""),
                violation_error_message="There's already an account with this email.",
            ),
        ]

    @property
    def user_time_zone(self) -> UserTimeZone:
        """The time zone to write times in for this user (UTC until they
        choose one)."""
        return UserTimeZone.of(self.time_zone)

    @property
    def should_be_asked_time_zone(self) -> bool:
        """Whether to ask the user for their time zone (once, rule 6)."""
        return UserTimeZone.should_ask(self.time_zone, self.time_zone_asked_at is not None)


class Tenant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    # How the workspace shows commit scores: letters or numbers (ScoreDisplay).
    score_display = models.CharField(
        max_length=10,
        choices=[(d.value, d.label) for d in ScoreDisplay],
        default=ScoreDisplay.LETTERS.value,
    )
    # Held to the free plan's limits (``app.domain.free_plan``): set for a
    # workspace founded through self-serve signup. Ones a GitGrit admin makes,
    # and those from before limits, have none.
    limited = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tenants"
        ordering = ["created_at"]

    def __str__(self):
        return self.name

    @property
    def score_representation(self):
        """How this workspace reads commit scores (``ScoreDisplay``)."""
        return ScoreDisplay.of(self.score_display).representation

    @property
    def plan_limits(self):
        """The free plan's ``PlanLimits`` for a limited workspace, else None."""
        return FREE_PLAN if self.limited else None


class Membership(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Admin"
        MEMBER = "member", "Member"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.MEMBER)
    # Who gave the current role, and when: set on joining and on every role
    # change. Empty ``granted_by`` on rows from before it was recorded.
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    granted_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "memberships"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "tenant"], name="unique_user_tenant"
            ),
        ]

    def __str__(self):
        return f"{self.user} — {self.tenant} ({self.role})"

    def grant(self, role: str, by) -> None:
        """Give this member ``role``, recording who gave it and when."""
        self.role = role
        self.granted_by = by
        self.granted_at = timezone.now()


class WorkspacePin(models.Model):
    """A workspace a user pinned to the top of their workspace picker.

    A preference, never access: the picker still lists only workspaces the
    user can open, so a pin outliving its membership just stops showing.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="workspace_pins",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="pins",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "workspace_pins"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "tenant"], name="unique_workspace_pin"
            ),
        ]

    def __str__(self):
        return f"{self.user} 📌 {self.tenant}"


class InvitationError(Exception):
    """An invitation that can't be used as asked. The message is for people."""


class WorkspaceInvitation(models.Model):
    """An offer to join a workspace, sent to an email address.

    Nobody is put in a workspace by someone else: an owner or admin invites,
    and the person accepts. The invitation goes to the address by email; the
    link carries a secret token (only its hash is stored), so following it
    proves the address is theirs. It is good for ``LIFETIME`` and only for an
    account with that address. Whether the inviter may invite for this role
    is ``Roster.check_invite``'s call, made when it is sent.
    """

    LIFETIME = timedelta(days=14)

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        DECLINED = "declined", "Declined"
        REVOKED = "revoked", "Revoked"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.CharField(max_length=10, choices=Membership.Role.choices)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    token_hash = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "workspace_invitations"
        ordering = ["-sent_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "email"],
                condition=models.Q(status="pending"),
                name="one_pending_invitation_per_email",
            ),
        ]

    def __str__(self):
        return f"Invitation for {self.email} to {self.tenant_id} ({self.status})"

    @staticmethod
    def normalise(email: str) -> str:
        return email.strip().lower()

    @staticmethod
    def hash_token(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    @classmethod
    def issue(cls, tenant, email: str, role: str, invited_by) -> tuple["WorkspaceInvitation", str]:
        """A new, unsaved invitation and the token for its link."""
        invitation = cls(tenant=tenant, email=cls.normalise(email), role=role, invited_by=invited_by)
        return invitation, invitation.renew()

    def renew(self, role: str | None = None, invited_by=None) -> str:
        """A fresh link and lifetime (sending it again); the old link stops
        working. Returns the new token."""
        if self.pk and not self.is_pending:
            raise InvitationError(f"This invitation was already {self.status}.")
        token = secrets.token_urlsafe(32)
        self.token_hash = self.hash_token(token)
        self.sent_at = timezone.now()
        self.expires_at = self.sent_at + self.LIFETIME
        if role:
            self.role = role
        if invited_by is not None:
            self.invited_by = invited_by
        return token

    @property
    def is_pending(self) -> bool:
        return self.status == self.Status.PENDING

    def is_open(self, now=None) -> bool:
        return self.is_pending and (now or timezone.now()) < self.expires_at

    def is_for(self, emails) -> bool:
        return self.email in {self.normalise(e) for e in emails if e}

    def accept(self, user, emails) -> None:
        """``user`` (whose addresses are ``emails``) takes the invitation."""
        self._require_open()
        if not self.is_for(emails):
            raise InvitationError(
                f"This invitation is for {self.email}. Sign in with that address to accept it."
            )
        self._close(self.Status.ACCEPTED)
        self.accepted_by = user

    def decline(self, emails) -> None:
        self._require_open()
        if not self.is_for(emails):
            raise InvitationError(f"This invitation is for {self.email}.")
        self._close(self.Status.DECLINED)

    def revoke(self) -> None:
        if not self.is_pending:
            raise InvitationError(f"This invitation was already {self.status}.")
        self._close(self.Status.REVOKED)

    def _require_open(self) -> None:
        if not self.is_pending:
            raise InvitationError(f"This invitation was already {self.status}.")
        if not self.is_open():
            raise InvitationError("This invitation has expired. Ask for a new one.")

    def _close(self, status) -> None:
        self.status = status
        self.closed_at = timezone.now()


class Platform(models.TextChoices):
    GITHUB = "github", "GitHub"
    GITLAB = "gitlab", "GitLab"
    # Not a Git platform: projects whose files arrive as uploaded archives
    # (e.g. a built app's dist) rather than from a repository. Each upload is
    # an ``ArtifactCommit``; see ``app.domain.artifacts``.
    ARTIFACT = "artifact", "Artifact"

    @classmethod
    def git_choices(cls):
        """The platforms a user can connect a Git account on."""
        return [(v, label) for v, label in cls.choices if v != cls.ARTIFACT]


class AuthMethod(models.TextChoices):
    PAT = "pat", "Personal Access Token"
    GITHUB_APP = "github_app", "GitHub App"


class PlatformConnection(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="platform_connections",
    )
    # Every creation path names the platform. The default only keeps rows
    # built without one (test factories) on a Git platform, never on ARTIFACT.
    platform = models.CharField(
        max_length=10, choices=Platform.choices, default=Platform.GITHUB
    )
    display_name = models.CharField(max_length=255)
    base_url = models.URLField(max_length=2048)
    # PAT connections store the encrypted token here; GitHub App connections
    # mint short-lived installation tokens on demand instead, so this is
    # nullable/blank for them.
    access_token = EncryptedCharField(max_length=1024, null=True, blank=True)
    # How this connection authenticates. Defaults to "pat" so existing rows
    # and PAT behavior are unchanged.
    auth_method = models.CharField(
        max_length=20,
        choices=AuthMethod.choices,
        default=AuthMethod.PAT,
    )
    # GitHub App installation details (populated only for github_app connections).
    installation_id = models.BigIntegerField(null=True, blank=True)
    account_login = models.CharField(max_length=255, null=True, blank=True)
    account_type = models.CharField(max_length=50, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "platform_connections"
        constraints = [
            # Artifact projects all hang off one credential-less connection.
            models.UniqueConstraint(
                fields=["tenant"],
                condition=models.Q(platform="artifact"),
                name="one_artifact_connection_per_tenant",
            ),
        ]

    def __str__(self):
        return f"{self.display_name} ({self.platform})"

    @property
    def github_app_manage_url(self):
        """Deep-link to GitHub's installation settings for App connections.

        Returns the org-scoped settings URL for Organization installations and
        the personal settings URL otherwise. Falsy (``None``) for PAT
        connections or App connections missing an ``installation_id``.
        """
        if self.auth_method != AuthMethod.GITHUB_APP or not self.installation_id:
            return None
        if self.account_type == "Organization" and self.account_login:
            return (
                f"https://github.com/organizations/{self.account_login}"
                f"/settings/installations/{self.installation_id}"
            )
        return f"https://github.com/settings/installations/{self.installation_id}"

    def get_access_token(self, repositories=None):
        """Return an access token usable for platform API calls.

        PAT connections return the stored (decrypted) token. GitHub App
        connections mint a short-lived installation token on demand, optionally
        scoped to ``repositories``.
        """
        if self.auth_method == AuthMethod.GITHUB_APP:
            # Local import avoids a module-load cycle (domain ← infrastructure).
            from app.infrastructure import github_app

            return github_app.get_installation_token(
                self.installation_id, repositories
            )
        return self.access_token

    @property
    def is_artifact(self) -> bool:
        return self.platform == Platform.ARTIFACT

    def save(self, *args, **kwargs):
        if not self.base_url and not self.is_artifact:
            self.base_url = (
                "https://api.github.com"
                if self.platform == Platform.GITHUB
                else "https://gitlab.com"
            )
        super().save(*args, **kwargs)


class LLMProviderType(models.TextChoices):
    """Provider identifiers that map directly to LiteLLM's provider prefixes.

    A configured model is handed to LiteLLM as ``f"{provider_type}/{model}"``
    (e.g. ``anthropic/claude-opus-4``, ``litellm_proxy/qwen-coder``), so these
    values intentionally mirror LiteLLM's provider IDs — no translation layer.
    """

    ANTHROPIC = "anthropic", "Anthropic"
    OPENAI = "openai", "OpenAI"
    AZURE = "azure", "Azure OpenAI"
    BEDROCK = "bedrock", "AWS Bedrock"
    VERTEX_AI = "vertex_ai", "Google Vertex AI"
    GEMINI = "gemini", "Google Gemini"
    MISTRAL = "mistral", "Mistral"
    OLLAMA = "ollama", "Ollama"
    LITELLM_PROXY = "litellm_proxy", "LiteLLM Proxy"


class LLMProvider(models.Model):
    """A workspace's LLM credential + endpoint. Mirrors PlatformConnection:
    a tenant can have many, including several of the same type with different
    keys. ``available_models`` is populated by discovery or manual entry."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="llm_providers",
    )
    provider_type = models.CharField(
        max_length=20, choices=LLMProviderType.choices
    )
    display_name = models.CharField(max_length=255)
    base_url = models.URLField(max_length=2048, blank=True, default="")
    api_key = EncryptedCharField(max_length=1024)
    available_models = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "llm_providers"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.display_name} ({self.provider_type})"


class LLMRole(models.Model):
    """Maps a fixed, code-defined role to a (provider, model) pair.

    The role set is static because the sandbox ``llm`` object exposes these
    roles as attributes in code (``llm.reasoning``, ``llm.code``). Users assign
    a provider + model to each role; they cannot invent new roles. Adding a
    role is a deliberate code change on both the app and sandbox sides.
    """

    class Name(models.TextChoices):
        REASONING = "reasoning", "Reasoning"
        CODE = "code", "Code"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="llm_roles",
    )
    name = models.CharField(max_length=20, choices=Name.choices)
    provider = models.ForeignKey(
        LLMProvider,
        on_delete=models.CASCADE,
        related_name="roles",
    )
    model = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "llm_roles"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "name"], name="unique_tenant_role"
            ),
        ]

    def __str__(self):
        return f"{self.name} → {self.provider.display_name}/{self.model}"


class LLMUsage(models.Model):
    """Tokens one model spent on one piece of work: an LLM standard's run, or a
    project's dependency map. Input and output are kept apart (priced apart).
    The provider's name is kept too, so usage stays readable after the
    provider is deleted."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="llm_usage")
    provider = models.ForeignKey(
        LLMProvider, on_delete=models.SET_NULL, null=True, blank=True, related_name="usage"
    )
    provider_name = models.CharField(max_length=255)
    model = models.CharField(max_length=255)
    category = models.CharField(max_length=20, choices=[(c.value, c.label) for c in UsageCategory])
    input_tokens = models.PositiveBigIntegerField(default=0)
    output_tokens = models.PositiveBigIntegerField(default=0)
    calls = models.PositiveIntegerField(default=0)
    project = models.ForeignKey(
        "Project", on_delete=models.SET_NULL, null=True, blank=True, related_name="llm_usage"
    )
    standard = models.ForeignKey(
        "Standard", on_delete=models.SET_NULL, null=True, blank=True, related_name="llm_usage"
    )
    standard_name = models.CharField(max_length=255, blank=True, default="")
    execution = models.ForeignKey(
        "StandardExecution", on_delete=models.SET_NULL, null=True, blank=True, related_name="llm_usage"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "llm_usage"
        indexes = [models.Index(fields=["tenant", "created_at"], name="idx_llm_usage_tenant_time")]

    def __str__(self):
        return f"{self.provider_name}/{self.model} {self.category}: {self.input_tokens} in, {self.output_tokens} out"

    @property
    def tokens(self) -> TokenCount:
        return TokenCount(self.input_tokens, self.output_tokens, self.calls)


class LLMBudget(models.Model):
    """A workspace's cap on one provider's model over a period
    (``ai_usage.TokenBudget`` holds the rules). Remembers the highest level
    already announced this period, so each warning goes out once."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="llm_budgets")
    provider = models.ForeignKey(LLMProvider, on_delete=models.CASCADE, related_name="budgets")
    model = models.CharField(max_length=255)
    period = models.CharField(max_length=10, choices=[(p.value, p.label) for p in BudgetPeriod])
    input_limit = models.PositiveBigIntegerField(null=True, blank=True)
    output_limit = models.PositiveBigIntegerField(null=True, blank=True)
    stop_at_limit = models.BooleanField(default=False)
    # The low-fuel mark: % left at which it warns; unset: only when used up.
    low_at_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    announced_period = models.CharField(max_length=20, blank=True, default="")
    announced_level = models.CharField(
        max_length=10, blank=True, default="", choices=[(b.value, b.value) for b in BudgetLevel]
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "llm_budgets"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "provider", "model", "period"], name="unique_llm_budget"
            ),
        ]

    def __str__(self):
        return f"{self.provider.display_name}/{self.model} {self.period}"

    @property
    def rules(self) -> TokenBudget:
        return TokenBudget(
            period=BudgetPeriod(self.period),
            input_limit=self.input_limit,
            output_limit=self.output_limit,
            stop_at_limit=self.stop_at_limit,
            low_at_percent=self.low_at_percent,
        )

    def announced(self, period_key: str) -> BudgetLevel:
        """The highest level announced in the period ``period_key`` names."""
        if self.announced_period != period_key or not self.announced_level:
            return BudgetLevel.OK
        return BudgetLevel(self.announced_level)


class WorkspaceUsageDay(models.Model):
    """One UTC day of a workspace's metered usage (``app.domain.usage``):
    the standard runs it queued and the most projects it held that day.

    A counter, not a view over ``StandardExecution``: runs are deleted with
    their project, but the usage they were has already happened."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="usage_days")
    day = models.DateField()
    executions = models.PositiveIntegerField(default=0)
    # Sandbox time the day's runs took, counted when each run finishes, and
    # how many runs that time covers (runs from before timing began have none).
    run_ms = models.PositiveBigIntegerField(default=0)
    timed_runs = models.PositiveIntegerField(default=0)
    peak_projects = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "workspace_usage_days"
        ordering = ["day"]
        constraints = [
            models.UniqueConstraint(fields=["tenant", "day"], name="unique_workspace_usage_day"),
        ]

    def __str__(self):
        return f"{self.tenant_id} {self.day}: {self.executions} runs, {self.peak_projects} projects"

    @property
    def usage(self) -> DayUsage:
        return DayUsage(self.day, self.executions, self.peak_projects, self.run_ms, self.timed_runs)


class ExecutionUsage(models.Model):
    """The executions one project ran on one trigger in one UTC day, inside
    a workspace's ``WorkspaceUsageDay`` total (``usage.ExecutionSlice``).

    The project is kept by id and name, not by foreign key: usage outlives
    the project, and deleted projects must never collide on one row."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="execution_usage")
    day = models.DateField()
    project_id = models.UUIDField()
    project_name = models.CharField(max_length=255)
    trigger = models.CharField(max_length=50)
    executions = models.PositiveIntegerField(default=0)
    run_ms = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "execution_usage"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "day", "project_id", "trigger"], name="unique_execution_usage"
            ),
        ]

    def __str__(self):
        return f"{self.day} {self.project_name} {self.trigger}: {self.executions}"

    @property
    def slice(self) -> ExecutionSlice:
        return ExecutionSlice(str(self.project_id), self.project_name, self.trigger, self.executions, self.run_ms)


class Project(models.Model):
    class Lifecycle(models.TextChoices):
        DEVELOPMENT = "development", "Development"
        STAGING = "staging", "Staging"
        PRODUCTION = "production", "Production"
        MAINTENANCE = "maintenance", "Maintenance"
        DEPRECATED = "deprecated", "Deprecated"
        ARCHIVED = "archived", "Archived"

    class DepsStatus(models.TextChoices):
        """State of the LLM dependency-inference run for this project."""

        NONE = "none", "Not analyzed"
        PENDING = "pending", "Queued"
        RUNNING = "running", "Analyzing"
        OK = "ok", "Analyzed"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="projects",
    )
    platform_connection = models.ForeignKey(
        PlatformConnection,
        on_delete=models.CASCADE,
        related_name="projects",
    )
    # Mirrors the connection's platform (see PlatformConnection.platform for
    # why there is a default).
    platform = models.CharField(
        max_length=10, choices=Platform.choices, default=Platform.GITHUB
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    full_path = models.CharField(max_length=2048)
    # Where the project starts inside its repository (``RootPath``): "" for
    # the whole repository, else a directory such as "apps/web". Several
    # projects may share one repository at different root paths (a monorepo).
    root_path = models.CharField(max_length=1024, blank=True, default="")
    web_url = models.URLField(max_length=2048)
    default_branch = models.CharField(max_length=255, default="main")
    webhook_id = models.CharField(max_length=255, blank=True, default="")
    webhook_secret = models.CharField(max_length=255, blank=True, default="")
    lifecycle = models.CharField(
        max_length=20,
        choices=Lifecycle.choices,
        default=Lifecycle.DEVELOPMENT,
    )
    owner = models.CharField(max_length=255, blank=True, default="")
    tags = models.JSONField(default=list, blank=True)
    languages = models.JSONField(default=list, blank=True)
    # LLM dependency-inference status (drives the dashboard "regenerating…" hint).
    deps_status = models.CharField(
        max_length=10,
        choices=DepsStatus.choices,
        default=DepsStatus.NONE,
    )
    deps_analyzed_at = models.DateTimeField(null=True, blank=True)
    deps_error = models.TextField(blank=True, default="")
    # Repository files the model actually read to build this map (capped at
    # 50). Empty until an analysis completes; lets anyone see what a map is
    # grounded in.
    deps_evidence = models.JSONField(default=list, blank=True)
    standards = models.ManyToManyField(
        "Standard",
        through="ProjectStandard",
        blank=True,
        related_name="projects",
    )
    # What the project is, for the architecture diagram: inferred, or taken
    # from the suggestion it was added from.
    kind = models.CharField(max_length=10, choices=ProjectKind.choices, default=ProjectKind.OTHER)
    # Frameworks/libraries/tools inferred by the dependency analysis (e.g.
    # Next.js, FastAPI, Terraform): tech labels on the diagram, merged with
    # ``languages``, so libraries show as labels, not as nodes.
    technologies = models.JSONField(default=list, blank=True)
    # The apps, services and libraries the analysis found inside this
    # whole-repository project's repository (``SuggestedProject.to_dict``
    # each): offered on the project page to add as projects of their own.
    suggested_projects = models.JSONField(default=list, blank=True)
    stacks = models.ManyToManyField(
        "Stack",
        through="ProjectStack",
        blank=True,
        related_name="projects",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "projects"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "platform_connection", "external_id", "root_path"],
                name="unique_tenant_connection_project_path",
            ),
        ]
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def is_artifact(self) -> bool:
        """True when the project's files arrive as uploaded archives (one
        ``ArtifactCommit`` each) instead of from a Git repository."""
        return self.platform == Platform.ARTIFACT

    @property
    def location(self) -> RootPath:
        """Where the project starts inside its repository."""
        return RootPath(self.root_path)

    @property
    def ref(self) -> str:
        """How the project is named to models and users: the repository's
        ``full_path`` for a whole-repository project, ``<full_path>#<root_path>``
        for a project inside a monorepo."""
        return f"{self.full_path}#{self.root_path}" if self.root_path else self.full_path

    @property
    def repository_label(self) -> str:
        """``org/repo`` plus ``/ apps/web`` for a project inside a repository."""
        return f"{self.full_path} / {self.root_path}" if self.root_path else self.full_path

    def covers(self, changed_paths) -> bool:
        """Does a change to these repository paths concern this project?
        ``None`` (unknown) always does; see ``RootPath.covers``."""
        return self.location.covers(changed_paths)

    def repository_projects(self):
        """The other projects on this project's repository (a monorepo)."""
        return Project.objects.filter(
            platform_connection_id=self.platform_connection_id, external_id=self.external_id
        ).exclude(pk=self.pk)

    def open_suggestions(self) -> list[SuggestedProject]:
        """The suggested projects not added yet."""
        added = set(self.repository_projects().values_list("root_path", flat=True))
        return SuggestedProject.still_open(
            (SuggestedProject.from_dict(d) for d in self.suggested_projects or []), added
        )


class Stack(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="stacks",
    )
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "stacks"
        ordering = ["name"]

    def __str__(self):
        return self.name


class ProjectStack(models.Model):
    """A project's membership of a stack. A monorepo's projects can belong to
    different stacks."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="project_stacks",
    )
    stack = models.ForeignKey(
        Stack,
        on_delete=models.CASCADE,
        related_name="project_stacks",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "project_stacks"
        constraints = [
            models.UniqueConstraint(fields=["project", "stack"], name="unique_project_stack"),
        ]

    def __str__(self):
        return f"{self.project} — {self.stack}"


class ProjectStandard(models.Model):
    """An attached standard: a workspace standard attached to one project.

    Only attached standards are candidates to run on a project; criteria
    (events, ref regex, languages) still filter within the attached set.
    ``importance`` (``app.domain.importance``) is how much the standard
    matters to this project.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="project_standards",
    )
    standard = models.ForeignKey(
        "Standard",
        on_delete=models.CASCADE,
        related_name="project_standards",
    )
    importance = models.CharField(
        max_length=importance_domain.MAX_LENGTH,
        choices=importance_domain.choices(),
        default=importance_domain.DEFAULT.value,
    )
    # What runs it (``app.domain.schedules``): every matching change, a cron
    # schedule, or both. Empty ``schedule`` runs on changes only. The
    # database defaults keep inserts from branches without these fields
    # working on a shared database.
    runs_on_changes = models.BooleanField(default=True, db_default=True)
    schedule = models.CharField(max_length=100, blank=True, default="", db_default="")
    schedule_time_zone = models.CharField(max_length=64, blank=True, default="", db_default="")
    # When the scheduler next runs it; empty without a schedule.
    next_scheduled_run_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "project_standards"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "standard"], name="unique_project_standard"
            ),
            models.CheckConstraint(
                condition=models.Q(importance__in=[i.value for i in importance_domain.Importance]),
                name="project_standard_importance_known",
            ),
            # Something must run it besides a person: changes, or a schedule.
            models.CheckConstraint(
                condition=models.Q(runs_on_changes=True) | ~models.Q(schedule=""),
                name="project_standard_runs_on_something",
            ),
        ]
        indexes = [
            models.Index(fields=["next_scheduled_run_at"], name="idx_project_standard_due"),
        ]

    def __str__(self):
        return f"{self.project} — {self.standard}"

    @property
    def standard_schedule(self) -> schedules.StandardSchedule:
        """What runs it, as the domain reads it."""
        trigger = schedules.RunTrigger.of(self.runs_on_changes, bool(self.schedule))
        if not trigger.on_schedule:
            return schedules.StandardSchedule(trigger)
        return schedules.StandardSchedule(
            trigger, schedules.CronSchedule(self.schedule, self.schedule_time_zone or "UTC")
        )

    @property
    def runs_only_on_schedule(self) -> bool:
        return not self.runs_on_changes and bool(self.schedule)

    def apply_schedule(self, schedule: schedules.StandardSchedule, now) -> bool:
        """Take ``schedule``; when its time changed, it is next due at its
        first time after ``now`` (rule 4). Returns whether anything changed;
        the caller saves."""
        before = (self.runs_on_changes, self.schedule, self.schedule_time_zone)
        self.runs_on_changes = schedule.runs_on_changes
        self.schedule = schedule.expression
        self.schedule_time_zone = schedule.time_zone
        after = (self.runs_on_changes, self.schedule, self.schedule_time_zone)
        if after[1:] != before[1:] or (self.schedule and self.next_scheduled_run_at is None):
            self.next_scheduled_run_at = schedule.next_run_after(now)
        return after != before

    def advance_schedule(self, now) -> None:
        """It ran (or was due) at ``now``: due next at its next time after."""
        self.next_scheduled_run_at = self.standard_schedule.next_run_after(now)

    @classmethod
    def set_importances(cls, project, importances: dict) -> None:
        """Set the importance of the project's attached standards from
        ``importances`` (standard id -> ``Importance``). Standards not
        attached to the project are ignored: importance only exists on an
        attachment."""
        by_value: dict[importance_domain.Importance, list[str]] = {}
        for standard_id, value in importances.items():
            by_value.setdefault(importance_domain.Importance(value), []).append(str(standard_id))
        for value, standard_ids in by_value.items():
            cls.objects.filter(project=project, standard_id__in=standard_ids).update(
                importance=value.value
            )


class StackDependency(models.Model):
    """A directed dependency between two stacks in a workspace.

    Renders as an edge in the dashboard architecture diagram (source depends
    on target). These are populated/maintained by an LLM as stacks and
    projects change; the optional ``label`` is the edge caption (e.g.
    "REST", "events", "shared DB").
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="stack_dependencies",
    )
    source = models.ForeignKey(
        Stack,
        on_delete=models.CASCADE,
        related_name="dependencies_out",
    )
    target = models.ForeignKey(
        Stack,
        on_delete=models.CASCADE,
        related_name="dependencies_in",
    )
    label = models.CharField(max_length=255, blank=True, default="")
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "stack_dependencies"
        constraints = [
            models.UniqueConstraint(
                fields=["source", "target"], name="unique_stack_dependency"
            ),
            models.CheckConstraint(
                condition=~models.Q(source=models.F("target")),
                name="stack_dependency_no_self_loop",
            ),
        ]

    def __str__(self):
        return f"{self.source} → {self.target}"


class ProjectDependency(models.Model):
    """A directed dependency between two projects in a workspace.

    Renders as an edge in the per-stack architecture diagram (source depends
    on target). When the two projects live in different stacks the edge
    crosses a stack boundary — that's how the stack view surfaces which of a
    stack's projects are public-facing (consumed from outside) and which
    reach out to projects in other stacks. Two projects of the same monorepo
    may depend on each other. Maintained by an LLM as repositories change;
    ``label`` is the optional edge caption.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="project_dependencies",
    )
    source = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="dependencies_out",
    )
    target = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="dependencies_in",
    )
    label = models.CharField(max_length=255, blank=True, default="")
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "project_dependencies"
        constraints = [
            models.UniqueConstraint(
                fields=["source", "target"], name="unique_project_dependency"
            ),
            models.CheckConstraint(
                condition=~models.Q(source=models.F("target")),
                name="project_dependency_no_self_loop",
            ),
        ]

    def __str__(self):
        return f"{self.source} → {self.target}"


class ExternalDependency(models.Model):
    """A relationship between a workspace project and a system outside the
    workspace.

    Direction distinguishes the two roles (both inferred by inspecting the
    project's files):
      * ``OUTBOUND`` — the project depends on an external service/provider
        (e.g. Stripe, Auth0). Rendered at the bottom of the stack diagram.
      * ``INBOUND`` — an external consumer depends on the project (e.g. a
        public API client, a partner system, external webhook senders).
        Rendered at the top (we must preserve its API).

    Unlike ProjectDependency (which links two workspace projects), the other
    end here is outside the workspace. Maintained by an LLM.
    """

    class Direction(models.TextChoices):
        OUTBOUND = "outbound", "We depend on it (provider)"
        INBOUND = "inbound", "It depends on us (consumer)"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="external_dependencies",
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="external_dependencies",
    )
    name = models.CharField(max_length=255)
    direction = models.CharField(
        max_length=10,
        choices=Direction.choices,
        default=Direction.OUTBOUND,
    )
    url = models.URLField(max_length=2048, blank=True, default="")
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "external_dependencies"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "name", "direction"],
                name="unique_project_external_dependency",
            ),
        ]

    def __str__(self):
        arrow = "←" if self.direction == self.Direction.INBOUND else "→"
        return f"{self.project} {arrow} {self.name}"


class InfrastructureComponent(models.Model):
    """A self-operated datastore/queue/cache/storage a project owns.

    These are stack-INTERNAL resources (a service abstracts its own
    databases), not external services — rendered as internal nodes inside the
    stack diagram, not on the workspace graph. Per project: two services with
    their own Postgres are two separate nodes. Maintained by an LLM.
    """

    class Kind(models.TextChoices):
        DATABASE = "database", "Database"
        CACHE = "cache", "Cache"
        QUEUE = "queue", "Queue / Stream"
        STORAGE = "storage", "Object storage"
        OTHER = "other", "Other"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="infrastructure_components",
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="infrastructure_components",
    )
    name = models.CharField(max_length=255)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.OTHER)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "infrastructure_components"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "name"], name="unique_project_infrastructure"
            ),
        ]

    def __str__(self):
        return f"{self.project} ⟐ {self.name}"


class DeliverySettings(models.Model):
    """How GitGrit tells that a project was deployed (``delivery`` holds the
    rules), and how the last look for deployments went. One per project,
    made on first use."""

    project = models.OneToOneField("Project", on_delete=models.CASCADE, related_name="delivery")
    strategy = models.CharField(
        max_length=20, choices=DeploymentStrategy.choices(), default=DeploymentStrategy.AUTO
    )
    # Comma-separated environment names that count as production; blank: the default.
    production_environments = models.CharField(max_length=255, blank=True, default="")
    release_tag_pattern = models.CharField(max_length=100, default="v*")
    deploy_workflow = models.CharField(max_length=255, blank=True, default="")
    deploy_branch = models.CharField(max_length=255, default="production")
    lead_time_start = models.CharField(
        max_length=10, choices=LeadTimeStart.choices(), default=LeadTimeStart.COMMIT
    )
    # The strategy the last refresh used: the chosen one, or what AUTO found.
    detected_strategy = models.CharField(
        max_length=20, choices=DeploymentStrategy.choices(), blank=True, default=""
    )
    refresh_requested_at = models.DateTimeField(null=True, blank=True)
    refreshed_at = models.DateTimeField(null=True, blank=True)
    refresh_error = models.TextField(blank=True, default="")
    # Commits on the default branch the running version lacks, as of the
    # last sync (None: not known).
    pending_commits = models.PositiveIntegerField(null=True, blank=True)
    oldest_pending_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "delivery_settings"

    def __str__(self):
        return f"{self.project} delivery: {self.strategy}"

    @property
    def production(self) -> ProductionEnvironment:
        return ProductionEnvironment.from_text(self.production_environments)

    @property
    def refreshing(self) -> bool:
        """A refresh was asked for and has not finished yet."""
        requested, done = self.refresh_requested_at, self.refreshed_at
        return requested is not None and (done is None or done < requested)

    @property
    def pending(self) -> PendingCommits | None:
        if self.pending_commits is None:
            return None
        return PendingCommits(self.pending_commits, self.oldest_pending_at)

    @property
    def strategy_in_use(self) -> DeploymentStrategy | None:
        """The strategy deployments are counted by: the chosen one, or the one
        detection settled on (None until a refresh has run)."""
        if self.strategy != DeploymentStrategy.AUTO:
            return DeploymentStrategy(self.strategy)
        return DeploymentStrategy(self.detected_strategy) if self.detected_strategy else None


class Deployment(models.Model):
    """A deployment to production a strategy found. Deployments from every
    strategy a project tried are kept, so switching strategy needs no
    refetch; the frequency counts only the strategy in use."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("Project", on_delete=models.CASCADE, related_name="deployments")
    strategy = models.CharField(max_length=20, choices=DeploymentStrategy.choices())
    external_id = models.CharField(max_length=255)
    sha = models.CharField(max_length=64)
    ref = models.CharField(max_length=255, blank=True, default="")
    environment = models.CharField(max_length=255, blank=True, default="")
    deployed_at = models.DateTimeField()
    succeeded = models.BooleanField(default=True)
    # When the commits it shipped were read (``shipped_commits``); None: not yet.
    changes_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "deployments"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "strategy", "external_id"], name="unique_project_deployment"
            ),
        ]
        indexes = [models.Index(fields=["project", "strategy", "deployed_at"])]
        ordering = ["-deployed_at"]

    def __str__(self):
        return f"{self.project} {self.sha[:7]} {self.deployed_at:%Y-%m-%d}"

    @property
    def event(self) -> DeploymentEvent:
        return DeploymentEvent(
            strategy=DeploymentStrategy(self.strategy),
            external_id=self.external_id,
            sha=self.sha,
            deployed_at=self.deployed_at,
            succeeded=self.succeeded,
            environment=self.environment,
            ref=self.ref,
        )


class ShippedCommit(models.Model):
    """A commit a deployment brought to production, for lead time."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    deployment = models.ForeignKey("Deployment", on_delete=models.CASCADE, related_name="shipped_commits")
    sha = models.CharField(max_length=64)
    authored_at = models.DateTimeField()
    first_parent_sha = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "shipped_commits"
        constraints = [
            models.UniqueConstraint(fields=["deployment", "sha"], name="unique_deployment_shipped_commit"),
        ]

    def __str__(self):
        return f"{self.deployment} {self.sha[:7]}"

    @property
    def facts(self) -> ShippedCommitFacts:
        return ShippedCommitFacts(sha=self.sha, authored_at=self.authored_at, first_parent_sha=self.first_parent_sha)


class PullRequest(models.Model):
    """A project's pull request, as last synced or reported by webhook."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("Project", on_delete=models.CASCADE, related_name="pull_requests")
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=500)
    author = models.CharField(max_length=255, blank=True, default="")
    author_is_bot = models.BooleanField(default=False)
    url = models.URLField(max_length=2048, blank=True, default="")
    draft = models.BooleanField(default=False)
    state = models.CharField(max_length=10, choices=PullRequestState.choices())
    base_ref = models.CharField(max_length=255, blank=True, default="")
    # The commit its merge put on the base branch (blank until merged).
    merge_commit_sha = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    # When it was ready for review (None: still a draft).
    ready_at = models.DateTimeField(null=True, blank=True)
    merged_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "pull_requests"
        constraints = [
            models.UniqueConstraint(fields=["project", "number"], name="unique_project_pull_request"),
        ]
        indexes = [
            models.Index(fields=["project", "state"]),
            models.Index(fields=["project", "updated_at"]),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.project} #{self.number}"

    @property
    def facts(self) -> PullRequestFacts:
        return PullRequestFacts(
            number=self.number,
            title=self.title,
            author=self.author,
            url=self.url,
            created_at=self.created_at,
            updated_at=self.updated_at,
            draft=self.draft,
            author_is_bot=self.author_is_bot,
            merged_at=self.merged_at,
            closed_at=self.closed_at,
            base_ref=self.base_ref,
            merge_commit_sha=self.merge_commit_sha,
            ready_at=self.ready_at,
        )


class APIToken(models.Model):
    """A long-lived bearer token for the public API (``grit_...``).

    Two kinds, never both owners at once:

    * **personal** — belongs to a user (profile page) and acts as that user:
      every workspace they are a member of, with their permissions.
    * **workspace** — belongs to a workspace (workspace settings, admins only)
      and reaches only that workspace, with no user behind it. Meant for CI/CD,
      so automation doesn't break when a person leaves.

    Only the SHA-256 of the token is stored.
    """

    class Kind(models.TextChoices):
        PERSONAL = "personal", "Personal"
        WORKSPACE = "workspace", "Workspace"

    PREFIXES = {Kind.PERSONAL: "grit_pat_", Kind.WORKSPACE: "grit_ws_"}

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="api_tokens",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="api_tokens",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    name = models.CharField(max_length=100)
    token_hash = models.CharField(max_length=64, unique=True)
    prefix = models.CharField(max_length=16)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "api_tokens"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(kind="personal", user__isnull=False, tenant__isnull=True)
                    | models.Q(kind="workspace", user__isnull=True, tenant__isnull=False)
                ),
                name="api_token_owner_matches_kind",
            ),
        ]

    def __str__(self):
        return f"{self.prefix}... ({self.name})"

    @classmethod
    def issue(cls, *, name: str, created_by, user=None, tenant=None) -> tuple["APIToken", str]:
        """Create a personal token (``user``) or a workspace token (``tenant``);
        return it with the raw token, which is shown once and never stored."""
        import hashlib

        kind = cls.Kind.PERSONAL if user is not None else cls.Kind.WORKSPACE
        raw = cls.PREFIXES[kind] + secrets.token_urlsafe(32)
        token = cls.objects.create(
            kind=kind,
            user=user,
            tenant=tenant,
            created_by=created_by,
            name=name,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            prefix=raw[:16],
        )
        return token, raw


class StandardLabel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="standard_labels",
    )
    name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "standard_labels"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "name"],
                name="unique_label_per_tenant",
            ),
        ]

    def __str__(self):
        return self.name


class LiveStandardManager(models.Manager):
    """Archived standards are kept for history but hidden everywhere else."""

    def get_queryset(self):
        return super().get_queryset().filter(archived_at__isnull=True)


class DraftCannotBeEnabled(ValueError):
    def __init__(self, name: str):
        super().__init__(
            f'"{name}" is a draft, and drafts never run. Turn off Draft first.'
        )


class Standard(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="standards",
    )
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    code = models.TextField(
        default='def evaluate(project):\n    return {"passed": True, "score": 100, "message": "OK", "details": {}}\n'
    )
    criteria = models.JSONField(default=dict, blank=True)
    test_cases = models.JSONField(default=list, blank=True)
    labels = models.ManyToManyField(StandardLabel, related_name="standards", blank=True)
    source_marketplace_standard = models.ForeignKey(
        "MarketplaceStandard",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="installed_standards",
    )
    source_version = models.IntegerField(null=True, blank=True)
    enabled = models.BooleanField(default=True)
    draft = models.BooleanField(default=False)
    ordinal = models.IntegerField(default=1000)
    # Deleting a standard archives it: past runs keep pointing at it and at
    # the versions they ran. Set means hidden and never run again.
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = LiveStandardManager()
    all_objects = models.Manager()

    class Meta:
        db_table = "standards"
        ordering = ["ordinal", "name"]

    def __str__(self):
        return self.name

    def set_enabled(self, enabled: bool) -> bool:
        """Turn the standard on or off. Returns whether it is now runnable.

        Drafts never run, so a draft can only be disabled."""
        if enabled and self.draft:
            raise DraftCannotBeEnabled(self.name)
        self.enabled = enabled
        self.save(update_fields=["enabled", "updated_at"])
        return self.enabled and not self.draft

    def archive(self) -> None:
        """Hide the standard and detach it from every project. Its versions
        and results stay, so past runs can still be explained."""
        self.archived_at = timezone.now()
        self.save(update_fields=["archived_at", "updated_at"])
        self.projects.clear()


class StandardVersion(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    standard = models.ForeignKey(
        Standard,
        on_delete=models.CASCADE,
        related_name="versions",
    )
    version = models.IntegerField()
    code = models.TextField()
    description = models.TextField(blank=True, default="")
    criteria = models.JSONField(default=dict, blank=True)
    test_cases = models.JSONField(default=list, blank=True)
    labels_snapshot = models.JSONField(default=list, blank=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    change_summary = models.CharField(max_length=255, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "standard_versions"
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["standard", "version"],
                name="unique_standard_version",
            ),
        ]

    def __str__(self):
        return f"{self.standard.name} v{self.version}"


class MarketplaceStandard(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.SlugField(max_length=255, unique=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    code = models.TextField()
    test_cases = models.JSONField(default=list, blank=True)
    criteria = models.JSONField(default=dict, blank=True)
    suggested_labels = models.JSONField(default=list, blank=True)
    version = models.IntegerField(default=1)
    author = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "marketplace_standards"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} v{self.version}"


class MarketplacePack(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.SlugField(max_length=255, unique=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    icon = models.CharField(max_length=10, blank=True, default="")
    standards = models.ManyToManyField(
        MarketplaceStandard, related_name="packs", blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "marketplace_packs"
        ordering = ["name"]

    def __str__(self):
        return self.name


class ArtifactCommit(models.Model):
    """One commit of an artifact project: an uploaded archive of its files
    (e.g. a built dist).

    An artifact project has no repository, so each upload is its commit, in
    the same terms: a ``sha`` (the archive's content hash, 40 hex characters
    like a Git SHA), a ``message``, a ``branch`` and an ``author``. A
    ``CommitCheck`` pins it by its ``sha`` like any commit, so branch health,
    commit history and polling a check work for uploads unchanged. Commits
    are kept until their project is deleted; the archive lives in the
    uploads storage under ``archive_key`` and goes with the commit
    (``app.signals``).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        "Project", on_delete=models.CASCADE, related_name="artifact_commits"
    )
    sha = models.CharField(max_length=40)
    message = models.TextField(blank=True, default="")
    branch = models.CharField(max_length=255)
    archive_key = models.CharField(max_length=1024)
    size = models.BigIntegerField()
    file_count = models.IntegerField()
    author = models.CharField(max_length=255, blank=True, default="")
    author_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="artifact_commits",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "artifact_commits"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "sha"], name="unique_artifact_commit_sha"
            ),
        ]
        indexes = [
            models.Index(
                fields=["project", "branch", "-created_at"],
                name="idx_artifact_commit_branch",
            ),
        ]

    @property
    def title(self) -> str:
        """The message's first line, as a commit's title."""
        return self.message.splitlines()[0] if self.message.strip() else ""

    def __str__(self):
        return f"{self.project} @ {self.sha[:7]}"


class CommitCheck(models.Model):
    """One check of one commit: the standards GitGrit ran on a project at a
    commit, grouped. Created when runs are queued; each of the check's
    ``StandardExecution`` rows links to it. Webhook runs know their commit up
    front; manual runs record the branch and the job pins the branch's head
    commit before it runs, so every standard in a check reads the same code.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        "Project", on_delete=models.CASCADE, related_name="commit_checks"
    )
    # The branch (or tag) the commit was checked on. A pull request's checks
    # sit on its source branch.
    branch = models.CharField(max_length=255)
    commit_sha = models.CharField(max_length=40, blank=True, default="")
    # When the commit was made, when known. A branch's current results come
    # from its newest commit, not its newest run: checking an old commit again
    # must not change the branch's (or the project's) health.
    committed_at = models.DateTimeField(null=True, blank=True)
    event_type = models.CharField(max_length=50)
    triggered_by = models.CharField(max_length=255, blank=True, default="")
    triggered_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="commit_checks",
    )
    # The standards the commit needs a finished result of to be scored, as
    # they stood when this check was queued: attached, enabled, not a draft,
    # matching the commit (``app.application.scoring``). Standard ids.
    expected_standard_ids = models.JSONField(default=list, blank=True)
    # The expected standards this check does not run but takes the newest
    # finished result of from the branch, from before it was queued: a
    # standard that runs only on a schedule, in a check of a change; the
    # standards not due, in a scheduled check (``app.domain.schedules``,
    # rule 5). Standard ids.
    carried_standard_ids = models.JSONField(default=list, blank=True, db_default=[])
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "commit_checks"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["project", "commit_sha"], name="idx_commit_check_sha"),
            models.Index(fields=["project", "branch", "created_at"], name="idx_commit_check_branch"),
        ]

    def __str__(self):
        return f"{self.branch}@{self.commit_sha[:7] or '?'}"


class StandardExecution(models.Model):
    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"
        ERROR = "error", "Error"
        SKIPPED = "skipped", "Skipped"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="standard_executions",
    )
    standard = models.ForeignKey(
        Standard,
        on_delete=models.SET_NULL,
        null=True,
        related_name="executions",
    )
    standard_name = models.CharField(max_length=255)
    event_type = models.CharField(max_length=50)
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.RUNNING,
    )
    score = models.IntegerField(default=0)
    message = models.TextField(blank=True, default="")
    details = models.JSONField(default=dict, blank=True)
    # Chronological execution log (level/message/t_ms entries) captured from the
    # sandbox — author log() calls plus the LLM agentic trace. Shown on the
    # execution detail page to help debug why a standard failed.
    logs = models.JSONField(default=list, blank=True)
    # How long the sandbox took on this run (wall time). Empty for runs that
    # never reached the sandbox and for runs from before it was measured.
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    triggered_by = models.CharField(max_length=255, blank=True, default="")
    triggered_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="standard_executions",
    )
    ref = models.CharField(max_length=255, blank=True, default="")
    # The snapshot of the standard that ran (its code and criteria at the
    # time), so a result can always be explained even after the standard
    # changes. Empty for runs recorded before snapshots were kept.
    standard_version = models.ForeignKey(
        "StandardVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="executions",
    )
    # The commit check this result belongs to; empty for runs recorded before
    # checks existed.
    commit_check = models.ForeignKey(
        CommitCheck,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="executions",
    )
    # The standard's importance on the project when it was queued; the score
    # weighs the result by it, so changing importance later rescores nothing.
    importance = models.CharField(
        max_length=importance_domain.MAX_LENGTH,
        choices=importance_domain.choices(),
        default=importance_domain.DEFAULT.value,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "standard_executions"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["project", "-created_at"],
                name="idx_standardexec_project_date",
            ),
            models.Index(
                fields=["standard", "-created_at"],
                name="idx_standardexec_standard_date",
            ),
        ]

    def __str__(self):
        return f"{self.standard_name} — {self.status} ({self.project})"

    def _run_result(self) -> StandardRunResult:
        return StandardRunResult(
            standard_id=str(self.standard_id),
            standard_name=self.standard_name,
            status=StandardRunStatus(self.status),
            standard_score=self.score,
            importance=importance_domain.Importance(self.importance),
        )

    @property
    def fails_the_commit(self) -> bool:
        """This run fails its commit: a Required standard that failed, once
        every other standard has a result
        (``scoring.StandardRunResult.fails_the_commit``)."""
        return self._run_result().fails_the_commit


class CommitScore(models.Model):
    """A commit's outcome, saved each time one of its checks has no run
    going (``app.domain.scoring``): failed, scored, or no score (a standard
    the check expected errored or never ran). A commit reads its newest. The
    project's score is the newest verdict (failed or scored) on its default
    branch."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="commit_scores"
    )
    # The check that decided it.
    commit_check = models.ForeignKey(
        CommitCheck, on_delete=models.CASCADE, related_name="scores"
    )
    branch = models.CharField(max_length=255)
    commit_sha = models.CharField(max_length=40)
    committed_at = models.DateTimeField(null=True, blank=True)
    # When its check ran (the check's ``created_at``): a branch shows the
    # score with the newest one.
    ordered_at = models.DateTimeField()
    # 0-100; None when a Required standard failed the commit, or when it has
    # no score (a standard errored or never ran). See ``outcome``.
    value = models.IntegerField(null=True, blank=True)
    # Every standard ran and a Required one failed: a verdict, so no value.
    failed = models.BooleanField(default=False)
    reason = models.TextField(blank=True, default="")
    # The results the score was decided from: each expected standard's
    # newest finished run.
    executions = models.ManyToManyField(
        StandardExecution, related_name="commit_scores", blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "commit_scores"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["project", "branch", "commit_sha"], name="idx_commit_score_commit"),
            models.Index(fields=["project", "branch", "-ordered_at"], name="idx_commit_score_branch"),
        ]
        constraints = [
            # Failed is a verdict, not a number.
            models.CheckConstraint(
                condition=models.Q(failed=False) | models.Q(value__isnull=True),
                name="commit_score_failed_has_no_value",
            ),
        ]

    def __str__(self):
        return f"{self.branch}@{self.commit_sha[:7]}: {self.outcome}"

    @property
    def outcome(self) -> CommitScoreOutcome:
        """Failed, scored or no score (``scoring.CommitScoreOutcome``)."""
        return CommitScoreOutcome.of(self.value, self.failed)


class FeedbackReport(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="feedback_reports",
    )
    user_email = models.CharField(max_length=320, blank=True, default="")
    tenant_slug = models.CharField(max_length=255, blank=True, default="")
    body = models.TextField()
    context = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "feedback_reports"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Feedback from {self.user_email or self.user_id or 'anonymous'} @ {self.created_at:%Y-%m-%d}"


class AccessRequestQuerySet(models.QuerySet):
    def reviewable(self):
        """What superusers see: requests whose email is confirmed. An
        unconfirmed sign-up hasn't reached them yet."""
        return self.filter(email_confirmed_at__isnull=False)


class AccessRequest(models.Model):
    """A person who signed up on a gated deployment and is waiting for a
    superuser to let them in.

    Their ``User`` exists from signup but stays inactive (``is_active=False``)
    until the request is approved, so every way in — web login, API tokens,
    CLI OAuth — refuses them without any gate of its own. Approval is the one
    place a pending user becomes active; rejection leaves them inactive.

    A request reaches superusers only once its email address is confirmed:
    at once for a Google/GitHub/GitLab sign-up (the provider vouches for it),
    after the confirmation link for an email + password one. Until then it
    can't be reviewed. With the onboarding form on, it is ready for review
    once the form is in too; that is when superusers are told.
    """

    objects = AccessRequestQuerySet.as_manager()

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="access_request",
    )
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING
    )
    # The onboarding form's answers (name, company, role, goals). Empty until
    # submitted; deployments that skip the form approve on the email alone.
    answers = models.JSONField(default=dict, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    # When the person proved they own the email address. Empty until then.
    email_confirmed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "access_requests"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Access request from {self.user.email} ({self.status})"

    @property
    def is_pending(self) -> bool:
        return self.status == self.Status.PENDING

    @property
    def is_submitted(self) -> bool:
        return self.submitted_at is not None

    @property
    def is_email_confirmed(self) -> bool:
        return self.email_confirmed_at is not None

    def is_ready_for_review(self, form_required: bool) -> bool:
        """Everything a superuser needs is in: a confirmed email and, when
        the onboarding form is on, the form."""
        return (
            self.is_pending
            and self.is_email_confirmed
            and (self.is_submitted or not form_required)
        )

    def confirm_email(self) -> bool:
        """Record that the address is proven. True the first time only."""
        if self.is_email_confirmed:
            return False
        self.email_confirmed_at = timezone.now()
        return True

    def submit(self, answers: dict) -> None:
        if not self.is_pending:
            raise ValueError("Only a pending request can be submitted.")
        self.answers = answers
        self.submitted_at = timezone.now()

    def approve(self, reviewer) -> None:
        self._review(self.Status.APPROVED, reviewer)
        self.user.is_active = True

    def reject(self, reviewer) -> None:
        self._review(self.Status.REJECTED, reviewer)
        self.user.is_active = False

    def _review(self, status, reviewer) -> None:
        if not self.is_pending:
            raise ValueError(f"This request was already {self.status}.")
        if not self.is_email_confirmed:
            raise ValueError("This person hasn't confirmed their email address yet.")
        self.status = status
        self.reviewed_by = reviewer
        self.reviewed_at = timezone.now()


class JoinRequest(models.Model):
    """A signed-in person asking to join a workspace, named by its owner.

    The mirror of ``WorkspaceInvitation``: there the workspace offers and the
    person accepts; here the person asks and an owner or admin answers.
    Approving adds them through the workspace rules, like any other member.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="join_requests")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="join_requests"
    )
    note = models.TextField(blank=True, default="")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "join_requests"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "user"],
                condition=models.Q(status="pending"),
                name="one_pending_join_request_per_user",
            )
        ]

    @property
    def is_pending(self) -> bool:
        return self.status == self.Status.PENDING

    def approve(self, reviewer) -> None:
        self._review(self.Status.APPROVED, reviewer)

    def decline(self, reviewer) -> None:
        self._review(self.Status.DECLINED, reviewer)

    def _review(self, status, reviewer) -> None:
        if not self.is_pending:
            raise ValueError(f"This request was already {self.status}.")
        self.status = status
        self.reviewed_by = reviewer
        self.reviewed_at = timezone.now()


class Notification(models.Model):
    """Aggregate root: one thing that happened in a workspace that people should
    hear about. It is a fact, not a message to anyone: who hears it is decided
    by notification routing
    (``app.domain.notifications.notification_routing``).

    Immutable once raised. Created only through the named constructors below
    (``could_not_evaluate``, ``standards_failing``, ``graph_failed``), which
    hold each kind's wording, severity and link.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    kind = models.CharField(max_length=100)
    severity = models.CharField(
        max_length=10,
        choices=[(s.value, s.value.title()) for s in Severity],
    )
    title = models.CharField(max_length=255)
    body = models.TextField(blank=True)
    url = models.CharField(max_length=500, blank=True)
    # Facts the screens and notification routing read: project id and name,
    # execution ids, trigger, score, and who triggered the run. Ids and short
    # values only; anything bigger is loaded from its own table.
    context = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notifications"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["tenant", "created_at"],
                name="idx_notification_tenant_date",
            ),
        ]

    def __str__(self):
        return f"{self.kind} — {self.title}"

    @property
    def triggered_by_user_ids(self) -> list[str]:
        """Users who started the run behind this notification, if any."""
        return list(self.context.get("triggered_by_user_ids", []))

    @property
    def subject(self) -> str:
        """What the notification is about, for its row: a project, a
        connection, a standard, a person. Older rows only named a project."""
        return self.context.get("subject") or self.context.get("project_name", "")

    @property
    def member_user_id(self) -> str | None:
        """The workspace member a membership notification is about."""
        return self.context.get("member_user_id")

    @property
    def actor_user_id(self) -> str | None:
        """Who made the change behind this notification, if a person did."""
        return self.context.get("actor_user_id")

    # --- Named constructors: one per kind ------------------------------------
    # Runs

    @classmethod
    def could_not_evaluate(
        cls, *, project, error, execution_id=None, execution_ids=(), trigger=None,
        triggered_by_user_ids=(),
    ):
        """A run could not complete at all. Critical: the project keeps
        showing its old score, so the workspace looks healthy when it is not.
        Links to the failed run's details, or the project when there is none."""
        url = (
            reverse("standard_execution_detail", args=[execution_id])
            if execution_id
            else reverse("project_detail", args=[project.pk])
        )
        return cls._new(
            project=project,
            kind=Kind.RUN_FAILED,
            severity=Severity.CRITICAL,
            title="GitGrit could not evaluate",
            body=plain_reason(error)
            or "The run stopped before it could score the project. Open it to see why.",
            url=url,
            context=_run_context(execution_ids, trigger, triggered_by_user_ids),
        )

    @classmethod
    def standards_failing(
        cls, *, project, failed_names, failed_standard_ids, execution_ids=(), score=None,
        trigger=None, triggered_by_user_ids=(),
    ):
        """A run finished with failed standards: one notification per run,
        naming up to three. ``score`` is the project's overall score."""
        n = len(failed_names)
        listing = ", ".join(failed_names[:3])
        if n > 3:
            listing += f" and {n - 3} more"
        context = _run_context(execution_ids, trigger, triggered_by_user_ids)
        context["failed_standard_ids"] = [str(i) for i in failed_standard_ids]
        if score is not None:
            context["score"] = round(score)
        return cls._new(
            project=project,
            kind=Kind.STANDARDS_FAILING,
            severity=Severity.WARNING,
            title=f"{n} standard{'s' if n != 1 else ''} failed",
            body=listing[:BODY_MAX],
            url=reverse("project_detail", args=[project.pk]) + "#compliance",
            context=context,
        )

    @classmethod
    def project_failed(
        cls, *, project, reason, execution_ids=(), trigger=None, triggered_by_user_ids=(),
    ):
        """A run failed the project: on its newest commit every standard has
        a result and a Required one failed. ``reason`` says which ("No
        secrets failing")."""
        context = _run_context(execution_ids, trigger, triggered_by_user_ids)
        context["grade"] = project.tenant.score_representation.represent(None, failed=True).text
        return cls._new(
            project=project,
            kind=Kind.PROJECT_CRITICAL,
            severity=Severity.CRITICAL,
            title="Project failed",
            body=f"{reason[:1].upper()}{reason[1:]}." if reason else "A Required standard failed.",
            url=reverse("project_detail", args=[project.pk]) + "#compliance",
            context=context,
        )

    @classmethod
    def required_unverified(
        cls, *, project, standard_names, execution_id=None, execution_ids=(), trigger=None,
        triggered_by_user_ids=(),
    ):
        """A run where a Required standard errored: GitGrit could not verify
        it, so the project has no grade for that commit. Names up to three
        and links to the first errored run."""
        n = len(standard_names)
        listing = ", ".join(standard_names[:3])
        if n > 3:
            listing += f" and {n - 3} more"
        url = (
            reverse("standard_execution_detail", args=[execution_id])
            if execution_id
            else reverse("project_detail", args=[project.pk]) + "#compliance"
        )
        return cls._new(
            project=project,
            kind=Kind.REQUIRED_UNVERIFIED,
            severity=Severity.CRITICAL,
            title=f"Could not verify {'a Required standard' if n == 1 else f'{n} Required standards'}",
            body=f"{listing} could not run, so the project has no grade.",
            url=url,
            context=_run_context(execution_ids, trigger, triggered_by_user_ids),
        )

    @classmethod
    def runs_timed_out(cls, *, project, execution_ids, triggered_by_user_ids=()):
        """Runs nobody finished in time were marked as errors."""
        n = len(execution_ids)
        return cls._new(
            project=project,
            kind=Kind.RUN_TIMED_OUT,
            severity=Severity.WARNING,
            title=f"{n} standard run{'s' if n != 1 else ''} timed out",
            body="Nothing finished them in time. Run them again from the project page.",
            url=reverse("project_detail", args=[project.pk]),
            context=_run_context(execution_ids, None, triggered_by_user_ids),
        )

    @classmethod
    def connection_broken(
        cls, *, project, connection, execution_ids=(), trigger=None, triggered_by_user_ids=(),
    ):
        """A run could not be evaluated because the Git connection no longer
        works (expired or revoked). Links to where it is reconnected."""
        context = _run_context(execution_ids, trigger, triggered_by_user_ids)
        context["connection_id"] = str(connection.pk)
        return cls._new(
            project=project,
            subject=connection.display_name,
            kind=Kind.CONNECTION_BROKEN,
            severity=Severity.CRITICAL,
            title="Git connection broken",
            body=f"GitGrit could not read {project.name}. Reconnect it in workspace settings.",
            url=reverse("tenant_settings") + "#section-connections",
            context=context,
        )

    # Dependency map

    @classmethod
    def graph_failed(cls, *, project, error):
        """A dependency map that used to build failed to rebuild. The map is
        built by the workspace's AI model, so it links to that setting."""
        return cls._new(
            project=project,
            kind=Kind.GRAPH_FAILED,
            severity=Severity.WARNING,
            title="Dependency graph failed",
            body=plain_reason(error) or "The map could not be rebuilt, so the last one is still shown.",
            url=reverse("tenant_settings") + "#section-llm",
            context={},
        )

    @classmethod
    def ai_provider_failed(cls, *, project, error):
        """The workspace's AI provider refused GitGrit (bad key, no credit, no
        access) while building ``project``'s map."""
        return cls._new(
            project=project,
            subject="AI provider",
            kind=Kind.AI_PROVIDER_FAILED,
            severity=Severity.CRITICAL,
            title="AI provider refused GitGrit",
            body=plain_reason(error)
            or "Check the AI provider's key and account in workspace settings.",
            url=reverse("tenant_settings") + "#section-llm",
            context={},
        )

    # AI budgets

    @classmethod
    def ai_budget(cls, *, budget, level, used):
        """A model's budget crossed a level this period: nearly used (80%) or
        used up. Says whether runs on the model now stop, and links to the
        budget in workspace settings."""
        rules = budget.rules
        name = f"{budget.provider.display_name} {budget.model}"
        percent = round(rules.share(used) * 100)
        if level is BudgetLevel.REACHED:
            kind, severity = Kind.AI_BUDGET_REACHED, Severity.CRITICAL
            title = f"AI budget used up: {name}"
            body = (
                f"{rules.period.label} budget used up ({percent}%). "
                + ("New runs on this model are stopped until it resets." if rules.stop_at_limit
                   else "Runs continue; turn on 'Stop at limit' to cap spend.")
            )
        else:
            kind, severity = Kind.AI_BUDGET_NEAR, Severity.WARNING
            left = max(0, 100 - percent)
            title = f"AI budget low: {name}, {left}% left"
            body = f"{rules.period.label} budget has {left}% left {rules.period.noun} (low mark {rules.low_at_percent}%)."
        return cls._new(
            tenant_id=budget.tenant_id,
            subject=name,
            kind=kind,
            severity=severity,
            title=title,
            body=body,
            url=reverse("tenant_settings") + "#section-llm",
            context={"budget_id": str(budget.pk), "level": str(level)},
        )

    # Workspace changes

    @classmethod
    def project_added(cls, *, project, actor):
        return cls._new(
            project=project,
            actor=actor,
            kind=Kind.PROJECT_ADDED,
            severity=Severity.INFO,
            title="Project added",
            body=f"{_display_name(actor)} added {project.name}.",
            url=reverse("project_detail", args=[project.pk]),
            context={},
        )

    @classmethod
    def project_removed(cls, *, tenant_id, project_name, actor):
        return cls._new(
            tenant_id=tenant_id,
            subject=project_name,
            actor=actor,
            kind=Kind.PROJECT_REMOVED,
            severity=Severity.INFO,
            title="Project removed",
            body=f"{_display_name(actor)} removed {project_name}.",
            url=reverse("project_list"),
            context={"project_name": project_name},
        )

    @classmethod
    def member_joined(cls, *, tenant_id, member, role, actor):
        return cls._new(
            tenant_id=tenant_id,
            subject=_display_name(member),
            actor=actor,
            kind=Kind.MEMBER_JOINED,
            severity=Severity.INFO,
            title="Member joined",
            body=f"{_display_name(actor)} added {_display_name(member)} as {role}.",
            url=reverse("tenant_settings") + "#section-members",
            context={"member_user_id": str(member.pk)},
        )

    @classmethod
    def join_requested(cls, *, tenant_id, asker, note):
        """Someone asked to join; the owners and admins answer from Members."""
        body = f"{_display_name(asker)} asked to join this workspace."
        if note:
            body += f' "{note}"'
        return cls._new(
            tenant_id=tenant_id,
            subject=_display_name(asker),
            actor=asker,
            kind=Kind.JOIN_REQUESTED,
            severity=Severity.WARNING,
            title="Asking to join",
            body=body[:BODY_MAX],
            url=reverse("tenant_settings") + "#section-members",
            context={"asker_user_id": str(asker.pk)},
        )

    @classmethod
    def member_removed(cls, *, tenant_id, member, actor):
        """Someone was removed from the workspace, or left it (``actor`` is
        then the member themselves)."""
        left = actor is not None and actor.pk == member.pk
        return cls._new(
            tenant_id=tenant_id,
            subject=_display_name(member),
            actor=actor,
            kind=Kind.MEMBER_REMOVED,
            severity=Severity.INFO,
            title="Member left" if left else "Member removed",
            body=(
                f"{_display_name(member)} left the workspace."
                if left
                else f"{_display_name(actor)} removed {_display_name(member)}."
            ),
            url=reverse("tenant_settings") + "#section-members",
            context={"member_user_id": str(member.pk)},
        )

    @classmethod
    def member_role_changed(cls, *, tenant_id, member, old_role, new_role, actor):
        return cls._new(
            tenant_id=tenant_id,
            subject=_display_name(member),
            actor=actor,
            kind=Kind.MEMBER_ROLE_CHANGED,
            severity=Severity.INFO,
            title="Role changed",
            body=f"{_display_name(actor)} made {_display_name(member)} {new_role} (was {old_role}).",
            url=reverse("tenant_settings") + "#section-members",
            context={"member_user_id": str(member.pk), "old_role": old_role, "new_role": new_role},
        )

    @classmethod
    def standard_changed(cls, *, standard, actor, activated=False):
        """A runnable standard's code was saved, or it was switched on. Either
        way it runs on its projects again, so scores may move."""
        verb = "activated" if activated else "changed"
        return cls._new(
            tenant_id=standard.tenant_id,
            subject=standard.name,
            actor=actor,
            kind=Kind.STANDARD_CHANGED,
            severity=Severity.INFO,
            title=f"Standard {verb}",
            body=f"{_display_name(actor)} {verb} {standard.name}. It runs on its projects again.",
            url=reverse("standard_detail", args=[standard.pk]),
            context={"standard_id": str(standard.pk), "activated": activated},
        )

    @classmethod
    def _new(
        cls, *, kind, severity, title, body, url, context, project=None, tenant_id=None,
        subject=None, actor=None,
    ):
        """Every notification names its ``subject`` (what the row is about: a
        project, a connection, a standard, a person), and the person behind it
        when there is one, so routing can leave them out."""
        base = {"subject": subject or (project.name if project else "")}
        if project is not None:
            base["project_id"] = str(project.pk)
            base["project_name"] = project.name
        if actor is not None:
            base["actor_user_id"] = str(actor.pk)
        title_max = cls._meta.get_field("title").max_length
        return cls(
            tenant_id=project.tenant_id if project is not None else tenant_id,
            kind=kind,
            severity=severity,
            title=title[:title_max],
            body=body,
            url=url,
            context={**base, **context},
        )


def _display_name(user) -> str:
    if user is None:
        return "Someone"
    return user.get_full_name() or user.email or user.username


def _run_context(execution_ids, trigger, triggered_by_user_ids):
    context = {"execution_ids": [str(e) for e in execution_ids]}
    if trigger:
        context["trigger"] = trigger
    if triggered_by_user_ids:
        context["triggered_by_user_ids"] = [str(u) for u in triggered_by_user_ids]
    return context


class InboxItem(models.Model):
    """One person's copy of a Notification in their inbox.

    Read state is personal, so it lives here and not on the Notification.
    Part of the Inbox aggregate (``app.domain.notifications.inbox``), which
    owns the rules for creating and reading items.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    notification = models.ForeignKey(
        Notification,
        on_delete=models.CASCADE,
        related_name="inbox_items",
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="inbox_items",
    )
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inbox_items"
        ordering = ["-created_at"]
        indexes = [
            # The bell: one user's unread items.
            models.Index(fields=["recipient", "read_at"], name="idx_inbox_item_unread"),
        ]

    def __str__(self):
        return f"{self.notification_id} → {self.recipient_id}"

    @property
    def is_unread(self) -> bool:
        return self.read_at is None


class DeliveryLog(models.Model):
    """Did delivering a Notification on one channel work?

    The dispatcher writes one row per channel it tried. It skips channels
    that already have a SENT row, so a re-run after a crash never delivers
    twice; a FAILED row is the record of what went wrong.
    """

    class Status(models.TextChoices):
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    notification = models.ForeignKey(
        Notification,
        on_delete=models.CASCADE,
        related_name="delivery_logs",
    )
    channel = models.CharField(max_length=50)
    status = models.CharField(max_length=10, choices=Status.choices)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notification_delivery_logs"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.notification_id} on {self.channel}: {self.status}"
