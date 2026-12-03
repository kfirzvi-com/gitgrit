from django.urls import path

from app.presentation.views import (
    GitHubMarketplaceWebhookView,
    GitHubWebhookView,
    GitLabWebhookView,
)

urlpatterns = [
    path("github/", GitHubWebhookView.as_view(), name="webhook-github"),
    path(
        "github/marketplace/",
        GitHubMarketplaceWebhookView.as_view(),
        name="webhook-github-marketplace",
    ),
    path("gitlab/", GitLabWebhookView.as_view(), name="webhook-gitlab"),
]
