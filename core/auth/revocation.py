"""Persist token revocations separately from account profile data."""

from contextlib import contextmanager
from math import isfinite
from time import time

import jwt
from django.apps import apps
from django.db import transaction


def user_not_before(username):
    """Read the cutoff from the database, bypassing the user object cache."""
    model = apps.get_model("core", "TokenRevocation")
    return (
        model.objects.filter(user__username=username)
        .values_list("not_before", flat=True)
        .first()
    )


def lock_user(user_id):
    model = apps.get_model("core", "User")
    return model.objects.all().prefetch_related(None).select_for_update().get(pk=user_id)


@transaction.atomic
def revoke(user_id):
    """Advance the cutoff and revoke saved refresh tokens in one transaction."""
    user = lock_user(user_id)
    model = apps.get_model("core", "TokenRevocation")
    moment = time()
    state, created = model.objects.get_or_create(
        user_id=user_id, defaults={"not_before": moment}
    )
    if not created:
        # Keep the cutoff monotonic even when workers' clocks disagree.
        state.not_before = max(moment, state.not_before + 0.000001)
        state.save(update_fields=["not_before"])

    user.clear_refresh_tokens()


def revoke_for_credential(credential, user_field):
    user = apps.get_model("core", "User")
    user_ids = (
        user.objects.all().filter(**{user_field: credential.pk})
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for user_id in user_ids:
        revoke(user_id)


def authentication_time(claims):
    return claims.raw.get("auth_time", claims.raw.get("origIat", claims.issued_at))


def assert_not_revoked(claims):
    not_before = user_not_before(claims.username)
    if not_before is None:
        return
    issued = authentication_time(claims)
    if type(issued) not in (int, float) or (isinstance(issued, float) and not isfinite(issued)):
        raise jwt.InvalidTokenError("token has no comparable authentication time")
    if issued <= not_before:
        raise jwt.InvalidTokenError("token predates revocation")


@contextmanager
def refresh_context(request, issued_at=None):
    """Keep the credential's original authentication time across refresh."""
    request._openimis_refresh_auth_time = issued_at
    try:
        yield
    finally:
        del request._openimis_refresh_auth_time


def remember_refresh_auth_time(context, claims):
    if hasattr(context, "_openimis_refresh_auth_time"):
        context._openimis_refresh_auth_time = authentication_time(claims)


def token_auth_time(context, username, issued_at):
    refreshed_at = getattr(context, "_openimis_refresh_auth_time", None)
    if refreshed_at is not None:
        return refreshed_at
    login = getattr(context, "_openimis_password_authentication", None)
    if login is not None and login[0] == username:
        return login[1]
    return issued_at
