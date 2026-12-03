"""Issuing tokens with the deployment keypair."""

import uuid
from time import time

import jwt

from core.auth import keys, revocation


def encode(payload, context=None):
    """Sign with the deployment private key, naming it in the `kid` header.

    The algorithm comes from `keys.algorithm()`, not from
    `jwt_settings.JWT_ALGORITHM`, which the assembly sets to RS256 from a dead
    branch that still hands over the per-user salt as the key.
    """
    provisioned = keys.signing_key()
    if provisioned is None:
        raise ValueError("JWT_SIGNING_KEY is not set")
    private_key, kid = provisioned

    now = time()
    payload["jti"] = str(uuid.uuid4())
    payload["nbf"] = int(now)
    payload["iat"] = int(now)
    payload["auth_time"] = revocation.token_auth_time(context, payload["username"], now)
    payload["sid"] = revocation.token_login_id(context) or str(uuid.uuid4())

    return jwt.encode(
        payload, private_key, algorithm=keys.algorithm(), headers={"kid": kid}
    )
