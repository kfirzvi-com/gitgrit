"""Free plan limits on self-serve workspaces: a workspace someone founds
through signup is held to 3 projects, 3,000 runs a month and 14 days of
history; workspaces an admin makes, and older ones, have no limits."""
from datetime import timedelta
from unittest import mock

import pytest
from django.test import TestCase, override_settings
from django.utils import timezone
from model_bakery import baker

from app.application import workspace_limits
from app.application.artifact_service import create_artifact_project
from app.application.standard_runs import enqueue_run
from app.application.workspace_service import create_own_workspace, create_workspace
from app.domain.models import CommitCheck, StandardExecution, WorkspaceUsageDay
from tests.api.test_public_api_artifacts import ArtifactAPITestCase
from tests.support import defer_patch


def _used(tenant, runs):
    WorkspaceUsageDay.objects.create(tenant=tenant, day=timezone.now().date(), executions=runs)


@pytest.mark.django_db
class TestWhoIsLimited(TestCase):
    @override_settings(SIGNUP_MODE="open")
    def test_self_serve_workspace_is_limited(self):
        assert create_own_workspace(baker.make("app.User"), "Acme").limited

    def test_a_limited_workspace_is_limited(self):
        assert create_workspace("Acme", baker.make("app.User"), limited=True).limited

    def test_admin_made_workspace_is_not(self):
        admin = baker.make("app.User", is_superuser=True)
        assert not create_workspace("Acme", baker.make("app.User"), by=admin).limited

    def test_existing_workspaces_are_not(self):
        assert not baker.make("app.Tenant").limited


@pytest.mark.django_db
class TestProjectLimit(TestCase):
    def test_fourth_project_is_refused(self):
        tenant = baker.make("app.Tenant", limited=True)
        baker.make("app.Project", tenant=tenant, _quantity=3)

        with pytest.raises(workspace_limits.PlanLimitReached, match="free plan allows 3 projects"):
            create_artifact_project(tenant, name="build", external_id="build-1")

    def test_archived_projects_count_too(self):
        tenant = baker.make("app.Tenant", limited=True)
        baker.make("app.Project", tenant=tenant, _quantity=2)
        baker.make("app.Project", tenant=tenant, lifecycle="archived")

        with pytest.raises(workspace_limits.PlanLimitReached):
            create_artifact_project(tenant, name="build", external_id="build-1")

    def test_unlimited_workspace_has_room(self):
        tenant = baker.make("app.Tenant")
        baker.make("app.Project", tenant=tenant, _quantity=10)

        assert create_artifact_project(tenant, name="build", external_id="build-1").created


class TestProjectLimitOverTheAPI(ArtifactAPITestCase):
    def test_answers_400_with_the_reason(self):
        self.tenant.limited = True
        self.tenant.save()
        baker.make("app.Project", tenant=self.tenant, _quantity=3)

        response = self.create()

        assert response.status_code == 400
        assert "free plan allows 3 projects" in response.content.decode()


@pytest.mark.django_db
class TestMonthlyRuns(TestCase):
    def setUp(self):
        self.tenant = baker.make("app.Tenant", limited=True, name="Acme")
        owner = baker.make("app.User", email="owner@example.com")
        baker.make("app.Membership", tenant=self.tenant, user=owner, role="owner")
        member = baker.make("app.User", email="m@example.com")
        baker.make("app.Membership", tenant=self.tenant, user=member, role="member")
        self.project = baker.make("app.Project", tenant=self.tenant)
        self.standard = baker.make("app.Standard", tenant=self.tenant)

    def test_runs_pause_at_the_limit(self):
        _used(self.tenant, 3_000)

        with defer_patch() as configure:
            summary = enqueue_run(self.project, [self.standard])

        assert summary["paused"] and summary["queued"] == 0
        assert "Runs are paused" in summary["message"]
        configure.assert_not_called()
        assert not StandardExecution.objects.exists()

    def test_runs_go_on_below_the_limit(self):
        _used(self.tenant, 2_999)

        with defer_patch():
            assert enqueue_run(self.project, [self.standard])["queued"] == 1

    def test_unlimited_workspace_never_pauses(self):
        tenant = baker.make("app.Tenant")
        project = baker.make("app.Project", tenant=tenant)
        _used(tenant, 50_000)

        with defer_patch():
            assert enqueue_run(project, [baker.make("app.Standard", tenant=tenant)])["queued"] == 1

    def test_crossing_80_percent_emails_owners_and_admins(self):
        _used(self.tenant, 2_399)

        with defer_patch(), mock.patch("app.tasks.send_email.defer") as send, \
                self.captureOnCommitCallbacks(execute=True):
            enqueue_run(self.project, [self.standard])

        kwargs = send.call_args.kwargs
        assert kwargs["template"] == "plan_runs_used"
        assert kwargs["to"] == ["owner@example.com"]
        assert kwargs["context"]["percent"] == 80

    def test_no_email_below_the_line(self):
        _used(self.tenant, 100)

        with defer_patch(), mock.patch("app.tasks.send_email.defer") as send, \
                self.captureOnCommitCallbacks(execute=True):
            enqueue_run(self.project, [self.standard])

        send.assert_not_called()

    def test_last_month_does_not_count(self):
        WorkspaceUsageDay.objects.create(
            tenant=self.tenant, day=timezone.now().date().replace(day=1) - timedelta(days=1), executions=5_000
        )
        assert workspace_limits.runs_this_month(self.tenant) == 0

    def test_branch_run_says_runs_are_paused(self):
        from app.application.commit_checks import run_on_branch

        paused = {"queued": 0, "already_running": 0, "paused": True, "message": "Runs are paused: x", "executions": []}
        with mock.patch("app.application.standard_runs.enqueue_run", return_value=paused):
            run = run_on_branch(self.project, "main", sha="abc1234")

        assert run.notice == "Runs are paused: x"


@pytest.mark.django_db
class TestHistory(TestCase):
    def _run(self, tenant, days_ago, standard=None, ref="main"):
        project = getattr(self, "project", None) or baker.make("app.Project", tenant=tenant)
        self.project = project
        check = baker.make(CommitCheck, project=project, branch=ref)
        run = baker.make(
            StandardExecution, project=project, standard=standard or self.standard, ref=ref, commit_check=check
        )
        when = timezone.now() - timedelta(days=days_ago)
        StandardExecution.objects.filter(pk=run.pk).update(created_at=when)
        CommitCheck.objects.filter(pk=check.pk).update(created_at=when)
        return run

    def test_old_results_go_but_the_latest_stays(self):
        tenant = baker.make("app.Tenant", limited=True)
        self.standard = baker.make("app.Standard", tenant=tenant)
        old = self._run(tenant, 30)
        latest = self._run(tenant, 20)
        recent_other = self._run(tenant, 2, standard=baker.make("app.Standard", tenant=tenant))

        assert workspace_limits.prune_history() == 1

        assert set(StandardExecution.objects.values_list("pk", flat=True)) == {latest.pk, recent_other.pk}
        assert not CommitCheck.objects.filter(pk=old.commit_check_id).exists()
        assert CommitCheck.objects.filter(pk=latest.commit_check_id).exists()

    def test_unlimited_workspace_keeps_everything(self):
        tenant = baker.make("app.Tenant")
        self.standard = baker.make("app.Standard", tenant=tenant)
        self._run(tenant, 300)
        self._run(tenant, 200)

        assert workspace_limits.prune_history() == 0
        assert StandardExecution.objects.count() == 2
