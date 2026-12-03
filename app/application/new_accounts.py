"""One account per email address.

The sign-in box looks for an account with the address before it signs
someone up, but two requests for one new address can both look before
either saves. ``claim_address`` closes that gap: called inside the
transaction that creates the user, it waits for any other signup of the same
address to finish, then looks again. The database has the last word: a
unique index on the lowercased address (``users_email_ci_unique``).
"""
from django.db import connection


class EmailTaken(Exception):
    """An account with this email address already exists."""


def claim_address(email: str):
    """Hold ``email`` (any casing) until the surrounding transaction ends.
    Raises ``EmailTaken`` when an account already has it. Call it inside
    ``transaction.atomic()``, before creating the user."""
    from allauth.account.utils import filter_users_by_email

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [email.lower()])
    users = filter_users_by_email(email)
    if users:
        raise EmailTaken(email)
