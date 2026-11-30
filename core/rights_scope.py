"""Which client-supplied export/dedup column paths may be read - the refusals.

OP-3353 / CVE-2026-82491, CVE-2026-82492: exports and the deduplication summary take
column paths from the client (``a__b__c``) and hand them to ``.values()`` /
``.values_list()``. The root rows are scoped by the list resolver, but a path can follow
any foreign key to any model, so without a check a column such as
``user_created__i_user__password`` puts a password hash - or ``private_key``, a JWT
signing salt - into the exported file.

This is a *faithful reduced* backport of ``core.rights_scope`` as it was merged on
``develop`` / ``release/26.10`` (OP-3353). It ships only the **rights-independent**
refusals that close CVE-2026-82491: a path that names a secret field, an unknown field,
a reverse or many-to-many relation, a lookup/transform after a concrete field, or a bad
JSON key is refused whatever the caller's rights. The per-relation query-right check
(``model_rights`` / ``has_model_right`` / ``Model.get_rights``, the CVE-2026-82492
defence-in-depth) lands with the rights-scope refactor on ``develop`` / ``release/26.10``
and is intentionally omitted here: no model on this branch declares ``get_rights``, so
that layer would deny every relation-crossing column and break all exports.

Function and variable names are kept identical to ``develop`` so a later reconciliation
with the full module is trivial. ``is_secret_key`` and ``SECRET_KEY_HINTS`` are inlined
from ``core.mutation_log_secrets`` (absent on this branch); keep the hint list identical.
"""

import logging
import re

logger = logging.getLogger(__name__)


def _model_label(model):
    return f"{model._meta.app_label}.{model._meta.model_name}"


# --- secret field names (inlined from develop's core.mutation_log_secrets) ------------
#
# Matched lowercased, by substring: `password`, `old_password`, `newPassword` and
# `user_password` are all covered by "password". The list is deliberately broad - a false
# positive only drops a column from an export, it never leaks one.

SECRET_KEY_HINTS = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "privatekey",
    "credential",
    "otp",
)


def is_secret_key(key):
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    return any(hint in lowered for hint in SECRET_KEY_HINTS)


# --- client-supplied field paths ------------------------------------------------------

FIELD_PATH_INVALID = "invalid"
FIELD_PATH_SECRET = "secret"

_JSON_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class FieldPathRefused(ValueError):
    """A client-supplied field path that may not be used, whatever the caller's rights."""

    def __init__(self, path, reason):
        super().__init__(f"field path {path!r} refused ({reason})")
        self.path = path
        self.reason = reason


def _is_stored_key(field, rest):
    target = getattr(field, "target_field", None)
    return len(rest) == 1 and target is not None and rest[0] == target.name


def field_path_relations(model, path):
    """
    The related models a ``__``-separated `path` crosses from `model`, in order.

    Raises `FieldPathRefused` when the path is unusable whatever the rights:

    * a segment that looks like a secret (`is_secret_key`);
    * an unknown field, a reverse or many-to-many relation (they multiply rows and reach
      sets of objects), or anything after a concrete field (lookups and transforms);
    * a key under a JSON field that is not a plain identifier.

    A foreign key as the last segment, or followed only by the field it points to
    (``group__id``), is the value stored on the row itself and crosses nothing.
    """
    from django.core.exceptions import FieldDoesNotExist
    from django.db.models import JSONField

    segments = path.split("__") if isinstance(path, str) else []
    if not segments or any(not segment for segment in segments):
        raise FieldPathRefused(path, FIELD_PATH_INVALID)

    crossed = []
    current = model
    for index, segment in enumerate(segments):
        if is_secret_key(segment):
            raise FieldPathRefused(path, FIELD_PATH_SECRET)
        try:
            field = current._meta.get_field(segment)
        except FieldDoesNotExist:
            raise FieldPathRefused(path, FIELD_PATH_INVALID)
        is_last = index == len(segments) - 1

        if field.is_relation:
            if not (field.concrete and (field.many_to_one or field.one_to_one)):
                raise FieldPathRefused(path, FIELD_PATH_INVALID)
            if is_last or _is_stored_key(field, segments[index + 1:]):
                # The value the foreign key stores on this row: nothing is joined.
                return crossed
            current = field.related_model
            crossed.append(current)
            continue

        if isinstance(field, JSONField):
            for key in segments[index + 1:]:
                if is_secret_key(key):
                    raise FieldPathRefused(path, FIELD_PATH_SECRET)
                if not _JSON_KEY.match(key):
                    raise FieldPathRefused(path, FIELD_PATH_INVALID)
            return crossed

        if not is_last:
            raise FieldPathRefused(path, FIELD_PATH_INVALID)
    return crossed


def refuse_unsafe_field_paths(model, paths):
    """
    The `paths` that may be read from rows of `model`, in request order.

    Each path `field_path_relations` refuses as structurally unsafe is dropped and
    logged. When paths were requested and none is left, PermissionError: a caller passing
    an empty list to ``values_list()`` would otherwise get every column of the model.

    This mirrors the tail of develop's ``authorized_field_paths`` with the per-relation
    query-right loop removed (see the module docstring).
    """
    allowed = []
    for path in paths:
        try:
            field_path_relations(model, path)
        except FieldPathRefused as refused:
            logger.warning(
                "%s: field path %r refused (%s)",
                _model_label(model), path, refused.reason,
            )
        else:
            allowed.append(path)
    if paths and not allowed:
        raise PermissionError("None of the requested columns may be read")
    return allowed
