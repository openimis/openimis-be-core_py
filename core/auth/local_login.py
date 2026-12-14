"""Who may still log in with an openIMIS password once an identity provider is in charge.

`local_login` in the core module configuration:

- ``enabled`` (the default): today's behaviour. Every account may use the local
  login, and every locally issued token is honoured.
- ``break_glass``: an identity provider authenticates interactive users. The
  local issuer stays registered next to it, but only for the break-glass
  accounts - the superusers - and for technical users, whose integrations have
  no identity provider to go to. That is what keeps a deployment reachable when
  the identity provider is down or misconfigured.
- ``disabled``: no interactive user logs in locally, superusers included.
  Technical users are unaffected.

The restriction is applied twice: at the password login (core.auth.login and
core.auth.basic) and when a locally issued token is decoded (core.auth.decode),
so a token minted before the switch stops working with it.

A break-glass account that has a confirmed second-factor device must present a
code as usual. One that has none still gets in on its password - an emergency
account that cannot be used is worse than one that is weak - but the login says
so: the caller receives BREAK_GLASS_NO_SECOND_FACTOR, and every break-glass
login is logged at WARNING.
"""

import logging

from django.core.exceptions import ImproperlyConfigured, ValidationError

from core.apps import CoreConfig

logger = logging.getLogger(__name__)

ENABLED = "enabled"
BREAK_GLASS = "break_glass"
DISABLED = "disabled"
MODES = (ENABLED, BREAK_GLASS, DISABLED)

#: Refusal of a password login, or of a locally issued token, for an account
#: that must come through the identity provider.
LOCAL_LOGIN_DISABLED = "LOCAL_LOGIN_DISABLED"
#: Warning returned with a break-glass login that had no second factor to ask.
BREAK_GLASS_NO_SECOND_FACTOR = "BREAK_GLASS_NO_SECOND_FACTOR"


def configure(cfg):
    """Apply the local_login key of a core configuration to CoreConfig.

    Called with the effective configuration by core.auth.policy.configure, which
    already reads the core row strictly and re-applies it on save.
    """
    CoreConfig.local_login = cfg.get("local_login", ENABLED)
    if CoreConfig.local_login != ENABLED:
        logger.warning("Local login restricted: %s", CoreConfig.local_login)


def mode():
    """The mode in force. Unknown or unreadable is refused, never guessed.

    Guessing "enabled" would reopen the local login to everyone on a typo, and
    guessing a restriction would lock out every user; ImproperlyConfigured makes
    the failure visible instead, the way core.auth.policy.mandates does.
    """
    if CoreConfig.local_login is None:
        _load()
    value = CoreConfig.local_login
    if value not in MODES:
        raise ImproperlyConfigured(
            f"local_login is {value!r}; it must be one of {', '.join(MODES)}."
        )
    return value


def _load():
    """Read only this key. Not policy.load(): that re-applies the whole
    second-factor policy, which would overwrite a policy set since start."""
    from core.auth import policy

    try:
        cfg = policy._read()
    except Exception as exc:
        raise ImproperlyConfigured(
            "The core configuration could not be read; refusing to decide "
            "who may log in locally until it can be."
        ) from exc
    configure(cfg)


def is_break_glass(user):
    """The break-glass accounts are the interactive superusers."""
    return bool(getattr(user, "is_superuser", False)) and user.i_user is not None


def _is_technical(user):
    return user.i_user is None and getattr(user, "t_user", None) is not None


def allowed(user):
    """Whether `user` may log in with an openIMIS password or hold a local token."""
    current = mode()
    if current == ENABLED or _is_technical(user):
        return True
    if current == BREAK_GLASS:
        return is_break_glass(user)
    return False


def break_glass_in_force(user):
    """True when this login is a break-glass login: the mode restricts and the
    user is one of the accounts it lets through."""
    return mode() == BREAK_GLASS and is_break_glass(user)


def validate_configuration(instance):
    cfg = instance._cfg
    if not isinstance(cfg, dict):
        # core.auth.policy.validate_configuration reports this shape error.
        return
    value = cfg.get("local_login", ENABLED)
    if value not in MODES:
        raise ValidationError(
            {"config": f"local_login must be one of {', '.join(MODES)}, not {value!r}."}
        )
