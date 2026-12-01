"""Server-side revocation of access tokens (OP-3372).

Access tokens are stateless JWTs. Without this, logging out only dropped the
browser cookies: a copied token kept working until it expired (24 h by
default).

The revocation state lives in the user's own ``json_ext``, under
``jwt_revocation`` - no table of its own, so no migration::

    {"jwt_revocation": {
        "sessions": {"<origIat>": <until>, ...},  # login sessions ended by logout
        "jti": {"<jti>": <exp>, ...},             # single tokens, when no origIat
        "revoked_before": <epoch s>,              # every token issued before this
    }}

Logout ends the whole login session, not just the token it was called with.
The front end refreshes the token every few minutes, and each refresh issues a
new token while the previous ones stay valid until they expire; all of them
carry the same ``origIat`` (the time of the login, which graphql_jwt copies on
refresh). Revoking by ``origIat`` therefore rejects every token of that login,
including copies of older ones, while the user's other logins keep working.

core.jwt.jwt_decode_user_key - the decode handler for GraphQL, the REST API
and the refresh mutation alike - already loads the user to find the key the
token is signed with, so checking this state costs no extra query.

Entries are only needed while the tokens they cover could still be valid, and
are pruned on every write, so the state stays a handful of entries.
"""
import logging
import time
from datetime import timedelta

from django.db import transaction
from graphql_jwt.settings import jwt_settings

logger = logging.getLogger(__name__)

JSON_EXT_KEY = "jwt_revocation"

# Logouts are rare and their entries expire within a token lifetime, so this is
# never reached in normal use. If it is, the oldest entries are folded into a
# revocation of all the user's earlier tokens rather than dropped, which would
# make revoked tokens valid again.
MAX_REVOKED_JTIS = 50


def _seconds(value):
    if isinstance(value, timedelta):
        return value.total_seconds()
    return value or 0


def _token_lifetime():
    """Seconds a token stays acceptable after it was issued."""
    return int(
        _seconds(jwt_settings.JWT_EXPIRATION_DELTA) + _seconds(jwt_settings.JWT_LEEWAY)
    )


def _state_of(json_ext):
    state = json_ext.get(JSON_EXT_KEY) if isinstance(json_ext, dict) else None
    return state if isinstance(state, dict) else {}


def is_token_revoked(payload, i_user):
    """True when this token, or every token of the user up to its issue time, was revoked."""
    if i_user is None:
        return False
    state = _state_of(i_user.json_ext)
    orig_iat = payload.get("origIat")
    if orig_iat is not None and str(orig_iat) in (state.get("sessions") or {}):
        return True
    jti = payload.get("jti")
    if jti and jti in (state.get("jti") or {}):
        return True
    revoked_before = state.get("revoked_before")
    if revoked_before is not None:
        issued_at = payload.get("nbf") or payload.get("iat")
        # No issue time to compare with: the revocation covers it.
        # Strictly before: a token issued in the second of the revocation is a
        # new login, not one of the tokens being revoked.
        if issued_at is None or issued_at < revoked_before:
            return True
    return False


def _prune(state, now):
    sessions = {
        orig_iat: until
        for orig_iat, until in (state.get("sessions") or {}).items()
        if isinstance(until, (int, float)) and until >= now
    }
    if sessions:
        state["sessions"] = sessions
    else:
        state.pop("sessions", None)
    jtis = {
        jti: exp
        for jti, exp in (state.get("jti") or {}).items()
        if isinstance(exp, (int, float)) and exp + _seconds(jwt_settings.JWT_LEEWAY) >= now
    }
    if jtis:
        state["jti"] = jtis
    else:
        state.pop("jti", None)
    revoked_before = state.get("revoked_before")
    if revoked_before is not None and revoked_before + _token_lifetime() < now:
        # Every token issued before it has expired anyway.
        state.pop("revoked_before", None)


def _update_state(i_user, change):
    """Apply ``change(state, now)`` to the user's revocation state.

    The row is locked so concurrent logouts don't overwrite each other's
    entries, and written with a plain UPDATE: InteractiveUser keeps history,
    and a logout is not a change to the user worth a history row. The cached
    copy is refreshed so the next decode sees the new state.
    """
    model = type(i_user)
    rows = model.objects.get_queryset().filter(pk=i_user.pk)
    with transaction.atomic():
        json_ext = rows.select_for_update().values_list("json_ext", flat=True).first()
        json_ext = dict(json_ext) if isinstance(json_ext, dict) else {}
        state = _state_of(json_ext)
        now = int(time.time())
        change(state, now)
        _prune(state, now)
        if state:
            json_ext[JSON_EXT_KEY] = state
        else:
            json_ext.pop(JSON_EXT_KEY, None)
        rows.update(json_ext=json_ext)
    i_user.json_ext = json_ext
    if hasattr(i_user, "update_cache"):
        i_user.update_cache()


def _interactive_user(username):
    from core.models import User

    if not username:
        return None
    user = User.objects.filter(username=username, *User.filter_validity()).first()
    return user.i_user if user and user.i_user else None


def revoke_token(payload):
    """Revoke the login session a decoded payload belongs to.

    With an ``origIat`` (the default: JWT_ALLOW_REFRESH), every token of that
    login is revoked - the one presented and all those refreshed before it.
    Without one, only the token itself, by its ``jti``.

    Returns False when there is nothing to address it by (neither origIat nor
    jti) or no interactive user to record it on.
    """
    orig_iat = payload.get("origIat")
    jti = payload.get("jti")
    i_user = _interactive_user(payload.get("username"))
    if (orig_iat is None and not jti) or i_user is None:
        return False
    exp = payload.get("exp") or int(time.time()) + _token_lifetime()

    def change(state, now):
        sessions = dict(state.get("sessions") or {})
        jtis = dict(state.get("jti") or {})
        if orig_iat is not None:
            # Refreshing needs a valid token of the session, so once this is
            # recorded no new token of it can be issued: every one of them was
            # issued by now, and none outlives a token lifetime from now.
            sessions[str(orig_iat)] = now + _token_lifetime()
        else:
            jtis[jti] = exp
        if len(sessions) + len(jtis) > MAX_REVOKED_JTIS:
            # See MAX_REVOKED_JTIS: revoke everything issued so far instead.
            state["revoked_before"] = now
            sessions, jtis = {}, {}
        state["sessions"] = sessions
        state["jti"] = jtis

    _update_state(i_user, change)
    return True


def revoke_user_tokens(username):
    """Revoke every token issued to ``username`` until now.

    Tokens issued afterwards (a new login) are not affected. Returns False when
    the user has no interactive account to record it on.
    """
    i_user = _interactive_user(username)
    if i_user is None:
        return False

    def change(state, now):
        state["revoked_before"] = now
        # Every session and token revoked one by one so far is covered now.
        state.pop("sessions", None)
        state.pop("jti", None)

    _update_state(i_user, change)
    logger.info("Revoked all access tokens issued so far to %s", username)
    return True
