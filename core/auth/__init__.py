def decode(token, context=None):
    """GRAPHQL_JWT["JWT_DECODE_HANDLER"]."""
    # Imported here, not at module level: the providers import core.auth.keys.
    from core.auth import revocation
    from core.auth.registry import resolve

    provider = resolve(token)
    claims = provider.verify(token)
    if provider.id == "local":
        _assert_local_token_allowed(claims)
    revocation.assert_not_revoked(claims)
    revocation.remember_refresh_auth_time(context, claims)
    return dict(claims.raw)


def _assert_local_token_allowed(claims):
    """A locally issued token is honoured only for accounts that may still log
    in locally (core.auth.local_login). Under the default mode that is everyone
    and nothing is read; otherwise one lookup, which also ends the tokens minted
    before the deployment restricted its local login.
    """
    import jwt

    from core.auth import local_login

    if local_login.mode() == local_login.ENABLED:
        return
    from core.models import User

    user = User.objects.filter(username=claims.username).first()
    if user is None or not local_login.allowed(user):
        raise jwt.InvalidTokenError(local_login.LOCAL_LOGIN_DISABLED)
