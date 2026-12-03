"""One account per email address.

The sign-in box looks for an account with the address before it signs
someone up, but two requests for one new address can both look before
either saves. ``claim_address`` closes that gap: called inside the
transaction that creates the user, it waits for any other signup of the same
address to finish, then looks again. The database has the last word: a
unique index on the lowercased address (``users_email_ci_unique``).

A signup that never followed its confirmation link holds the address but
owns nothing: anyone may type that address and a password, as if new, and
the account is theirs to confirm (``awaits_email_confirmation``). That way
no one can squat on someone else's address.
"""
import logging

from django.db import connection
from django.utils.crypto import salted_hmac

from app.domain.models import AccessRequest

logger = logging.getLogger("app.access")


class EmailTaken(Exception):
    """An account with this email address already exists."""


def awaits_email_confirmation(user) -> bool:
    """A password signup that hasn't followed its confirmation link yet:
    inactive, never signed in, and its request still waits for the link."""
    return (
        not user.is_active
        and user.last_login is None
        and AccessRequest.objects.filter(
            user=user, status=AccessRequest.Status.PENDING, email_confirmed_at__isnull=True
        ).exists()
    )


def waiting_account(users):
    """The one account among ``users`` (those with an address) that is still
    waiting for its link, or None."""
    return users[0] if len(users) == 1 and awaits_email_confirmation(users[0]) else None


def sign_up_over(user, password: str) -> None:
    """Someone signs up with the address of ``user``, an account still
    waiting for its link: it takes their password. A new link goes out, and
    the old signup's browser no longer counts as theirs (``signup_marker``)."""
    user.set_password(password)
    user.save(update_fields=["password"])
    logger.info("signup: %s signed up again before confirming", user.email)


def signup_marker(user) -> str:
    """Names this signup of ``user``: kept in the browser that made it, and
    different after anyone signs up over it (a new password)."""
    return salted_hmac("gitgrit.signup-marker", user.password).hexdigest()


def claim_address(email: str):
    """Hold ``email`` (any casing) until the surrounding transaction ends.
    Returns the account still waiting for its link with this address, to
    sign up again over it, or None when no account has it. Raises
    ``EmailTaken`` when a real account has it. Call it inside
    ``transaction.atomic()``, before creating the user."""
    from allauth.account.utils import filter_users_by_email

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [email.lower()])
    users = filter_users_by_email(email)
    if not users:
        return None
    waiting = waiting_account(users)
    if waiting is None:
        raise EmailTaken(email)
    return waiting
