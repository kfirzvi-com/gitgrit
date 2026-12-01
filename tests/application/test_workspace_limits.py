"""Free plan limits on self-serve workspaces: a workspace someone founds
through signup is held to 3 projects; workspaces an admin makes, and older
ones, have no limits."""
import pytest
from django.test import TestCase, override_settings
from model_bakery import baker

from app.application import workspace_limits
from app.application.artifact_service import create_artifact_project
from app.application.workspace_service import create_own_workspace, create_workspace
from tests.api.test_public_api_artifacts import ArtifactAPITestCase


@pytest.mark.django_db
@override_settings(SIGNUP_MODE="open")
class TestWhoIsLimited(TestCase):
    def test_self_serve_workspace_is_limited(self):
        assert create_own_workspace(baker.make("app.User"), "Acme").limited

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
