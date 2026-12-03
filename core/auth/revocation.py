"""Persist token revocations separately from account profile data."""

from contextlib import contextmanager
from hashlib import sha256
from math import isfinite
from time import time

import jwt
from django.apps import apps
from django.db import transaction
from graphql_jwt.settings import jwt_settings


def _user_state(username):
    model = apps.get_model("core", "TokenRevocation")
    return (
        model.objects.filter(user__username=username)
        .values_list("not_before", "revoked_logins")
        .first()
    )


def user_not_before(username):
    """Read the cutoff from the database, bypassing the user object cache."""
    state = _user_state(username)
    return state[0] if state else None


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
        previous = state.not_before
        state.not_before = moment if previous is None else max(moment, previous + 0.000001)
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


def login_id(payload):
    sid = payload.get("sid")
    if isinstance(sid, str) and 0 < len(sid) <= 100:
        return sid
    original_iat = payload.get("origIat")
    if type(original_iat) is int:
        return f"legacy:{original_iat}"
    jti = payload.get("jti")
    if isinstance(jti, str) and 0 < len(jti) <= 94:
        return f"token:{jti}"
    return None


def _assert_current(username, issued, session):
    state = _user_state(username)
    if state is None:
        return
    not_before, revoked_logins = state
    if session is not None and session in revoked_logins:
        expires = revoked_logins[session]
        if expires is None or expires >= time():
            raise jwt.InvalidTokenError("login session has been revoked")
    if not_before is None:
        return
    if type(issued) not in (int, float) or (isinstance(issued, float) and not isfinite(issued)):
        raise jwt.InvalidTokenError("token has no comparable authentication time")
    if issued <= not_before:
        raise jwt.InvalidTokenError("token predates revocation")


def assert_not_revoked(claims):
    _assert_current(claims.username, authentication_time(claims), login_id(claims.raw))


def _revocation_expiry(exp):
    if not jwt_settings.JWT_VERIFY_EXPIRATION:
        return None
    leeway = jwt_settings.JWT_LEEWAY
    if hasattr(leeway, "total_seconds"):
        leeway = leeway.total_seconds()
    lifetime = jwt_settings.JWT_EXPIRATION_DELTA.total_seconds()
    refresh_window = jwt_settings.JWT_REFRESH_EXPIRATION_DELTA.total_seconds()
    return max(float(exp or 0), time() + lifetime + refresh_window) + leeway


@transaction.atomic
def revoke_login(user_id, session, exp=None):
    lock_user(user_id)
    model = apps.get_model("core", "TokenRevocation")
    state, _ = model.objects.get_or_create(user_id=user_id)
    now = time()
    sessions = {
        key: expiry for key, expiry in state.revoked_logins.items()
        if expiry is None or expiry >= now
    }
    expiry = _revocation_expiry(exp)
    previous = sessions.get(session, 0)
    sessions[session] = None if expiry is None or previous is None else max(expiry, previous)
    state.revoked_logins = sessions
    state.save(update_fields=["revoked_logins"])


def _saved_refresh_model():
    return apps.get_model("core", "SavedRefreshLogin")


def _token_digest(token):
    return sha256(token.encode()).hexdigest()


def bind_saved_refresh(result):
    token = str(result.refresh_token)
    result.refresh_token = token
    model = _saved_refresh_model()
    now = time()
    model.objects.filter(expires_at__lt=now).delete()
    model.objects.update_or_create(
        token_digest=_token_digest(token),
        defaults={
            "login_id": result.payload["sid"],
            "authenticated_at": result.payload["auth_time"],
            "expires_at": now + jwt_settings.JWT_REFRESH_EXPIRATION_DELTA.total_seconds(),
        },
    )


def saved_refresh_login(token, saved_token):
    state = _saved_refresh_model().objects.filter(token_digest=_token_digest(token)).first()
    if state:
        return state.login_id, state.authenticated_at
    return f"refresh:{saved_token.pk}", saved_token.created.timestamp()


def assert_saved_refresh_current(user, issued_at, session):
    _assert_current(user.username, issued_at, session)


@contextmanager
def refresh_context(request, issued_at=None, session=None):
    """Keep the original authentication time and login ID across refresh."""
    request._openimis_refresh_auth_time = issued_at
    request._openimis_refresh_login = session
    try:
        yield
    finally:
        del request._openimis_refresh_auth_time
        del request._openimis_refresh_login


def remember_refresh_auth_time(context, claims):
    if hasattr(context, "_openimis_refresh_auth_time"):
        context._openimis_refresh_auth_time = authentication_time(claims)
        context._openimis_refresh_login = login_id(claims.raw)


def token_login_id(context):
    return getattr(context, "_openimis_refresh_login", None)


def token_auth_time(context, username, issued_at):
    refreshed_at = getattr(context, "_openimis_refresh_auth_time", None)
    if refreshed_at is not None:
        return refreshed_at
    login = getattr(context, "_openimis_password_authentication", None)
    if login is not None and login[0] == username:
        return login[1]
    return issued_at
