"""The login exchange: a password, then - for a user who has one - a second factor.

One function, two callers: the tokenAuth mutation (core.schema) and
api_fhir_r4's LoginView, which take the same credentials over different
transports and mint the same JWT. Both call authenticate_login and map
SecondFactorError to their own error shape; neither decides anything about the
second factor itself, so a new channel or a policy change lands here once.

Nothing here mints a token or opens a session. The caller does both after this
returns - which is what keeps the second factor ahead of the token and the
session a login issues. The two credentials no login flow hands out are closed
separately: core.auth.basic asks the same mfa_required before honouring HTTP
Basic, and the Django admin's own form is gone - core.auth.admin_login sends it
to the frontend login, whose session open_admin_session then provides.
"""

import logging

from django.contrib.auth.signals import user_login_failed

from core.auth import devices, local_login, policy, second_factor
from core.services.userServices import user_authentication

logger = logging.getLogger(__name__)

#: Password accepted; the user has a confirmed device and sent no code.
SECOND_FACTOR_REQUIRED = "SECOND_FACTOR_REQUIRED"
#: A code was sent and no device of the user's accepted it.
INVALID_SECOND_FACTOR = "INVALID_SECOND_FACTOR"
#: Every device the code could be for is backing off; nothing was tried.
SECOND_FACTOR_THROTTLED = "SECOND_FACTOR_THROTTLED"
#: The policy binds the user and they have no confirmed device to present.
SECOND_FACTOR_ENROLMENT_REQUIRED = "SECOND_FACTOR_ENROLMENT_REQUIRED"


class SecondFactorError(Exception):
    """The password was right and the second factor was missing or wrong.

    str() is the code, so a GraphQL caller that lets it propagate produces
    errors[0].message == code - the shape INCORRECT_CREDENTIALS already has.
    `extensions` is copied onto the GraphQL error by graphql-core
    (GraphQLLocatedError reads it off original_error), so detail such as
    lockedUntil reaches the client without the mutation touching it.
    """

    def __init__(self, code, **extensions):
        super().__init__(code)
        self.code = code
        # Always carries the code too: extensions.code is where GraphQL
        # clients conventionally look, message is where this schema puts it.
        self.extensions = {"code": code, **extensions}


class LocalLoginDisabled(SecondFactorError):
    """The password was right, and this account must log in through the
    identity provider (core.auth.local_login).

    A SecondFactorError on purpose: every caller of authenticate_login already
    turns one into its own error shape, so this refusal reaches the GraphQL and
    REST logins without either of them changing.
    """

    def __init__(self):
        super().__init__(local_login.LOCAL_LOGIN_DISABLED)


def mfa_required(user):
    """Whether this login must present a second factor.

    Two things make it so: the user has a confirmed device - enrolment binds,
    whatever the policy says - or the deployment's policy binds them (every
    interactive user, or the roles it names). This is the one place the
    question is asked. A deployment that delegates the second factor to an
    identity provider changes this body and nothing else.
    """
    return devices.has_second_factor(user) or policy.mandates(user)


def authenticate_login(request, username, password, otp=None, otp_device=None):
    """Verify the whole login and return the user, or raise.

    Password failures raise what user_authentication raises today, unchanged,
    and before any second factor is looked at. A user for whom mfa_required
    holds must also pass `otp` - a code from any confirmed device, or from the
    one `otp_device` names (a Device.persistent_id). Both arrive straight from
    the client.
    """
    user = user_authentication(request, username, password)
    # After the password, not before: refusing earlier would answer a wrong
    # password and a restricted account differently, and enumerate accounts.
    if not local_login.allowed(user):
        raise LocalLoginDisabled()
    if local_login.break_glass_in_force(user):
        return _break_glass_login(request, user, username, otp, otp_device)
    if not mfa_required(user):
        return user
    return _second_factor(request, user, username, otp, otp_device)


def _break_glass_login(request, user, username, otp, otp_device):
    """A superuser logging in locally while an identity provider is in charge.

    With a confirmed device the code is required as for anyone. Without one the
    password is accepted - whatever the policy says - and the login carries a
    warning, because a break-glass account that cannot be used defeats its
    purpose.
    """
    logger.warning("Break-glass login by %s", user.username)
    if devices.has_second_factor(user):
        return _second_factor(request, user, username, otp, otp_device)
    logger.warning("Break-glass account %s has no second factor", user.username)
    if request is not None:
        request._openimis_login_warnings = [local_login.BREAK_GLASS_NO_SECOND_FACTOR]
    return user


def _second_factor(request, user, username, otp, otp_device):
    if not devices.has_second_factor(user):
        # The policy binds a user who has nothing to present. Ahead of the otp
        # branch so a stray code reads as "enrol" rather than as a wrong code,
        # and no signal is sent below, because nothing was guessed.
        raise SecondFactorError(SECOND_FACTOR_ENROLMENT_REQUIRED)
    if not otp:
        raise SecondFactorError(SECOND_FACTOR_REQUIRED)

    result = second_factor.verify(user, otp, device_id=otp_device)
    if result.ok:
        return user

    if result.outcome == second_factor.THROTTLED:
        # Deliberately ahead of the signal below: no device was tried, so
        # nothing was guessed wrong. axes' budget is scoped to the IP by
        # default, and charging the retries a user makes during django-otp's
        # back-off would lock out everyone behind it.
        lifted = result.locked_until.isoformat() if result.locked_until else None
        raise SecondFactorError(SECOND_FACTOR_THROTTLED, lockedUntil=lifted)

    # Counted like a wrong password: axes listens for this signal, and the
    # lockout budget is per login, not per factor.
    user_login_failed.send(
        sender=__name__, credentials={"username": username}, request=request
    )
    # INVALID and NO_DEVICES both land here on purpose: NO_DEVICES with an
    # otp_device means the id named a device that is not this user's, and a
    # distinct answer would confirm the id exists.
    raise SecondFactorError(INVALID_SECOND_FACTOR)
