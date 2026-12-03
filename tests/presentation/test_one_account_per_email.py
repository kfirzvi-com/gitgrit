"""One account per email address, whichever way someone signs up: the
sign-in box, "Create a new account", a provider, or two signups at once."""
import threading
from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from allauth.core import context
from allauth.socialaccount.forms import SignupForm as SocialSignupForm
from allauth.socialaccount.helpers import complete_social_login
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.db import IntegrityError, close_old_connections
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from app.application import access, invitations
from app.application.new_accounts import EmailTaken
from app.presentation.views.access_views import EMAIL_TAKEN_MESSAGE
from app.domain.models import User

PASSWORD = "a-long-passphrase"


def _accounts(email):
    return User.objects.filter(email__iexact=email).count()


@pytest.mark.django_db
@override_settings(SIGNUP_MODE="open")
class TestOneAccountPerEmail(TestCase):
    def setUp(self):
        cache.clear()  # allauth's rate limits live there

    def _sign_in_box(self, email, password=PASSWORD, **extra):
        with mock.patch("app.tasks.send_email.defer"):
            return self.client.post(
                reverse("account_login"), {"login": email, "password": password, **extra}
            )

    def test_signing_up_with_a_confirmed_address_is_a_sign_in(self):
        user = User.objects.create(email="real@example.com", username="real")
        user.set_password(PASSWORD)
        user.save()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)

        response = self._sign_in_box("real@example.com", password="another-long-passphrase")

        assert response.status_code == 200  # wrong password, nothing made
        assert _accounts("real@example.com") == 1
        user.refresh_from_db()
        assert user.check_password(PASSWORD)

    def test_any_casing_is_the_same_address(self):
        self._sign_in_box("new@example.com")
        self.client.cookies.clear()

        self._sign_in_box("New@Example.COM", password="another-long-passphrase")
        self._sign_in_box("NEW@example.com", new_account="1")

        assert _accounts("new@example.com") == 1

    def test_create_a_new_account_with_a_taken_address_is_refused(self):
        user = User.objects.create(email="taken@example.com", username="taken")
        user.set_password(PASSWORD)
        user.save()

        response = self._sign_in_box("taken@example.com", new_account="1")

        assert EMAIL_TAKEN_MESSAGE.replace("'", "&#x27;") in response.content.decode()
        assert _accounts("taken@example.com") == 1

    @override_settings(SIGNUP_MODE="approval")
    def test_an_unconfirmed_signup_is_signed_up_over_not_duplicated(self):
        self._sign_in_box("new@example.com")
        self.client.cookies.clear()

        response = self._sign_in_box("new@example.com", password="another-long-passphrase", new_account="1")

        assert response.headers["Location"] == reverse("access_request_status")
        assert _accounts("new@example.com") == 1
        assert User.objects.get(email="new@example.com").check_password("another-long-passphrase")

    @override_settings(SIGNUP_MODE="approval")
    def test_a_provider_signup_cannot_be_signed_up_over(self):
        """GitHub, GitLab or Google proved the address: that account is in at
        once, never waiting for a link, so typing its address is a sign-in."""
        from app.presentation.auth_adapters import SocialAccountAdapter
        from types import SimpleNamespace

        adapter = SocialAccountAdapter()
        request = RequestFactory().get("/")
        SessionMiddleware(lambda r: None).process_request(request)
        user = adapter.new_user(request, None)
        user.email, user.username = "gh@example.com", "gh"
        with mock.patch("app.tasks.send_email.defer"):
            adapter.save_user(request, SimpleNamespace(user=user, save=lambda request: user.save()))

        self._sign_in_box("gh@example.com", password="strangers-passphrase", new_account="1")

        user.refresh_from_db()
        assert user.is_active
        assert not user.check_password("strangers-passphrase")
        assert _accounts("gh@example.com") == 1

    def test_the_database_refuses_a_second_account_in_any_casing(self):
        User.objects.create(email="db@example.com", username="db-1")

        with pytest.raises(IntegrityError):
            User.objects.create(email="DB@Example.com", username="db-2")

    def test_accounts_without_an_email_are_not_limited(self):
        User.objects.create(email="", username="no-email-1")
        User.objects.create(email="", username="no-email-2")

        assert User.objects.filter(email="").count() == 2

    def test_provider_signup_with_a_taken_address_makes_no_second_account(self):
        self._sign_in_box("new@example.com")

        request = RequestFactory().get("/accounts/github/login/callback/")
        SessionMiddleware(lambda r: None).process_request(request)
        MessageMiddleware(lambda r: None).process_request(request)
        request.user = AnonymousUser()

        with context.request_context(request):
            account = SocialAccount(provider="github", uid="4242")
            sociallogin = SocialLogin(
                user=User(email="new@example.com", username="new-gh"),
                account=account,
                provider=account.get_provider(request),
                email_addresses=[
                    EmailAddress(email="new@example.com", verified=True, primary=True)
                ],
            )
            response = complete_social_login(request, sociallogin)
            # allauth stops at its signup form instead of making the account...
            assert response.headers["Location"] == reverse("socialaccount_signup")
            # ...and that form refuses the taken address in any casing.
            for email in ("new@example.com", "NEW@Example.com"):
                form = SocialSignupForm(sociallogin=sociallogin, data={"email": email})
                assert not form.is_valid()
                assert "email" in form.errors

        assert _accounts("new@example.com") == 1
        assert not SocialAccount.objects.filter(uid="4242").exists()


@pytest.mark.django_db(transaction=True)
@override_settings(SIGNUP_MODE="open")
class TestSignupsAtTheSameMoment(TransactionTestCase):
    def test_two_signups_racing_make_one_account(self):
        """Two requests for one new address, both past the sign-in box's
        "anyone with this email?" look before either has saved. Usernames
        are made different on purpose: the same username would only fail by
        luck of timing."""
        start = threading.Barrier(2)
        refused = []

        def distinct_username(adapter, request, user):
            user.username = f"race-{threading.get_ident()}"

        def sign_up():
            try:
                start.wait()
                access.register_with_password("race@example.com", PASSWORD)
            except EmailTaken:
                refused.append(True)
            finally:
                close_old_connections()

        with mock.patch(
            "allauth.account.adapter.DefaultAccountAdapter.populate_username",
            side_effect=distinct_username,
            autospec=True,
        ):
            threads = [threading.Thread(target=sign_up) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        # The second either signs up over the first (still unconfirmed) or is
        # refused; never a second account.
        assert _accounts("race@example.com") == 1
        assert len(refused) <= 1

    def test_a_confirmed_address_is_refused_in_any_casing(self):
        user = access.register_with_password("taken@example.com", PASSWORD)
        EmailAddress.objects.filter(user=user).update(verified=True)
        user.is_active = True
        user.save()

        with pytest.raises(EmailTaken):
            access.register_with_password("Taken@Example.com", PASSWORD)
        assert _accounts("taken@example.com") == 1

    @override_settings(SIGNUP_MODE="approval")
    def test_an_invitation_signs_up_over_an_unconfirmed_signup(self):
        from model_bakery import baker

        with mock.patch("app.tasks.send_email.defer"):
            squatted = access.register_with_password("invited@example.com", "strangers-passphrase")
        owner = baker.make("app.Membership", role="owner", user__email="owner@example.com")
        with mock.patch("app.tasks.send_email.defer"):
            invitation = invitations.invite(owner.tenant, "invited@example.com", "member", owner.user)

        user = invitations.sign_up_and_accept(invitation, "invited@example.com", PASSWORD)

        user.refresh_from_db()
        assert user.pk == squatted.pk
        assert user.is_active
        assert user.check_password(PASSWORD)
        assert _accounts("invited@example.com") == 1
