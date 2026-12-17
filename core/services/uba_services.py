"""
Write path of the UserBusinessAccess (UBA) links, and the derivation of the dedicated
tables from them.

`create_user_business_access`, `update_user_business_access` and
`delete_user_business_accesses` are what the GraphQL mutations
`createUserBusinessAccess` / `updateUserBusinessAccess` / `deleteUserBusinessAccess` run;
a module may call them directly. They do not check rights, the caller does (the
mutations demand `CoreConfig.gql_mutation_*_user_business_access_perms`).

A link is validated against the link-type registry (`core.uba_link_types`): its code must
be registered for the model of the linked object. The object is referenced by primary
key or uuid and stored by primary key, as `UserBusinessAccess.has_access` expects.
"""
import logging
from datetime import datetime

from django.core.exceptions import ValidationError
from django.db import transaction

from core.models import User, UserBusinessAccess
from core.models.user_business_access import resolve_business_content_type
from core.uba_link_types import is_valid_for

logger = logging.getLogger(__name__)


def _model_has_field(model, name):
    return any(field.name == name for field in model._meta.fields)


def _live_rows(model):
    """The rows of `model` that are not deleted, whichever marker its family uses."""
    queryset = model.objects.all()
    if _model_has_field(model, "validity_to"):
        # a versioned model keeps its history in the same table
        queryset = queryset.filter(validity_to__isnull=True)
    elif _model_has_field(model, "active"):
        queryset = queryset.filter(active=True)
    return queryset


def resolve_business_object_pk(model_label, object_ref):
    """
    Resolve a business object reference (primary key or uuid) to the primary key of the
    live row it designates, or None when there is none.
    """
    content_type = resolve_business_content_type(model_label)
    model = content_type.model_class() if content_type else None
    if model is None or object_ref in (None, ""):
        return None
    queryset = _live_rows(model)
    if _model_has_field(model, "uuid") and model._meta.pk.name != "uuid":
        try:
            pk = queryset.filter(uuid=object_ref).values_list("pk", flat=True).first()
        except (ValidationError, ValueError, TypeError):
            pk = None
        if pk is not None:
            return pk
    try:
        return queryset.filter(pk=object_ref).values_list("pk", flat=True).first()
    except (ValidationError, ValueError, TypeError):
        return None


def resolve_core_user(user_ref):
    """The core User a link is for: its id (a uuid), else its interactive user's uuid."""
    if isinstance(user_ref, User):
        return user_ref
    if not user_ref:
        return None
    for lookup in ("id", "i_user__uuid"):
        try:
            user = User.objects.filter(**{lookup: user_ref}).first()
        except (ValidationError, ValueError, TypeError):
            user = None
        if user is not None:
            return user
    return None


def _check_dates(date_valid_from, date_valid_to):
    if date_valid_from and date_valid_to and date_valid_to < date_valid_from:
        raise ValidationError("core.uba.validation.date_valid_to_before_date_valid_from")


def _check_link(business_access):
    """Registry, object and duplicate checks on a link about to be saved."""
    link_type = (business_access.link_type or "").strip()
    if not link_type:
        raise ValidationError("core.uba.validation.link_type_required")
    if not is_valid_for(link_type, business_access.model_label):
        raise ValidationError(
            f"'{link_type}' is not a UBA link type registered for "
            f"{business_access.model_label or 'any model'}"
        )
    _check_dates(business_access.date_valid_from, business_access.date_valid_to)
    if business_access.active:
        duplicate = UserBusinessAccess.objects.filter(
            user_id=business_access.user_id,
            link_type=link_type,
            content_type_id=business_access.content_type_id,
            object_id=business_access.object_id,
            active=True,
        )
        if business_access.pk:
            duplicate = duplicate.exclude(pk=business_access.pk)
        if duplicate.exists():
            raise ValidationError("core.uba.validation.duplicate_link")


def _set_object(business_access, model_label, object_ref):
    content_type = resolve_business_content_type(model_label)
    if content_type is None:
        raise ValidationError(f"Unknown business object model '{model_label}'")
    object_pk = resolve_business_object_pk(content_type, object_ref)
    if object_pk is None:
        raise ValidationError(f"No {model_label} matching '{object_ref}'")
    business_access.content_type = content_type
    business_access.object_id = str(object_pk)


@transaction.atomic
def create_user_business_access(data, user=None):
    """
    Create one link. `data` keys: `user_id` (core User id, or its interactive user's
    uuid), `link_type`, `business_object_model` ('app_label.model'), `object_id` (primary
    key or uuid of the object), optional `date_valid_from` (default now),
    `date_valid_to` and `active` (default True). `user` is the acting user, recorded in
    the history.
    """
    core_user = resolve_core_user(data.get("user_id"))
    if core_user is None:
        raise ValidationError(f"No user matching '{data.get('user_id')}'")
    business_access = UserBusinessAccess(
        user=core_user,
        link_type=(data.get("link_type") or "").strip(),
        active=data.get("active", True) is not False,
    )
    if data.get("date_valid_from"):
        business_access.date_valid_from = data["date_valid_from"]
    business_access.date_valid_to = data.get("date_valid_to")
    _set_object(business_access, data.get("business_object_model"), data.get("object_id"))
    _check_link(business_access)
    business_access.save(user=user)
    return business_access


def _get_by_uuid(uuid):
    try:
        # .all() first: a plain QuerySet, which the object cache does not answer
        business_access = UserBusinessAccess.objects.all().filter(uuid=uuid).first()
    except (ValidationError, ValueError, TypeError):
        business_access = None
    if business_access is None:
        raise ValidationError(f"No user business access matching '{uuid}'")
    return business_access


@transaction.atomic
def update_user_business_access(data, user=None):
    """
    Update the link `data["uuid"]`. Every other key is optional and left as it is when
    absent: `link_type`, `business_object_model` and `object_id` (the object; the model
    defaults to the current one), `date_valid_from`, `date_valid_to` (a key present with
    None clears it) and `active`. The user a link belongs to cannot change.
    """
    business_access = _get_by_uuid(data.get("uuid"))
    if data.get("link_type"):
        business_access.link_type = data["link_type"].strip()
    if data.get("business_object_model") or data.get("object_id") not in (None, ""):
        model_label = data.get("business_object_model") or business_access.model_label
        object_ref = data.get("object_id")
        if object_ref in (None, ""):
            object_ref = business_access.object_id
        _set_object(business_access, model_label, object_ref)
    if data.get("date_valid_from"):
        business_access.date_valid_from = data["date_valid_from"]
    if "date_valid_to" in data:
        business_access.date_valid_to = data["date_valid_to"]
    if data.get("active") is not None:
        business_access.active = data["active"]
        business_access.date_deactivated = None if data["active"] else datetime.now()
    _check_link(business_access)
    business_access.save(user=user, silent=True)
    return business_access


@transaction.atomic
def delete_user_business_accesses(uuids, user=None):
    """
    Soft delete the links `uuids` (active=False, their history kept). Returns the list of
    `(uuid, error message)` of the ones that could not be deleted, empty on success.
    """
    errors = []
    for uuid in uuids or []:
        try:
            business_access = _get_by_uuid(uuid)
            if business_access.active:
                # what OpenIMISHistoryMixin.delete writes, plus the deactivation date
                business_access.active = False
                business_access.date_deactivated = datetime.now()
                business_access.save(user=user)
        except ValidationError as exc:
            errors.append((uuid, "; ".join(exc.messages)))
    return errors

