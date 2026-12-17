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

Health insurance credentials: openIMIS still reads the claim administrator's health
facility from `ClaimAdmin.health_facility` and the enrolment officer's villages from
`OfficerVillage`. Each write touching a CLAIM_ADMIN or ENROLMENT link therefore aligns
those tables on the user's valid links (`align_claim_admin_with_business_access`,
`align_officer_villages_with_business_access`). The derivation never assigns a role:
granting the rights stays a role decision.
"""
import logging
from datetime import datetime

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction

from core.models import User, UserBusinessAccess
from core.models.user_business_access import resolve_business_content_type
from core.uba_link_types import is_valid_for

logger = logging.getLogger(__name__)

# the loc_type of a district, the level an enrolment officer's own location sits at
DISTRICT_LOCATION_TYPE = "D"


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


def _audit_user_id(user):
    return getattr(user, "id_for_audit", None) if user is not None else None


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
    align_business_access_tables(
        core_user, [business_access.link_type], audit_user_id=_audit_user_id(user))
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
    link_types = {business_access.link_type}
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
    link_types.add(business_access.link_type)
    align_business_access_tables(
        business_access.user, link_types, audit_user_id=_audit_user_id(user))
    return business_access


@transaction.atomic
def delete_user_business_accesses(uuids, user=None):
    """
    Soft delete the links `uuids` (active=False, their history kept). Returns the list of
    `(uuid, error message)` of the ones that could not be deleted, empty on success.
    """
    errors = []
    touched = {}
    for uuid in uuids or []:
        try:
            business_access = _get_by_uuid(uuid)
            if business_access.active:
                # what OpenIMISHistoryMixin.delete writes, plus the deactivation date
                business_access.active = False
                business_access.date_deactivated = datetime.now()
                business_access.save(user=user)
            touched.setdefault(business_access.user_id, (business_access.user, set()))[1].add(
                business_access.link_type)
        except ValidationError as exc:
            errors.append((uuid, "; ".join(exc.messages)))
    for core_user, link_types in touched.values():
        align_business_access_tables(core_user, link_types, audit_user_id=_audit_user_id(user))
    return errors


def business_access_object_pks(core_user, link_type, model_label, now=None):
    """
    Primary keys of the objects of `model_label` `core_user` holds a valid link on under
    `link_type`, oldest link first so that "the first one" is stable.
    """
    content_type = resolve_business_content_type(model_label)
    if content_type is None or core_user is None:
        return []
    object_ids = UserBusinessAccess.objects.filter(
        UserBusinessAccess.valid_q(now),
        user_id=core_user.id,
        link_type=link_type,
        content_type=content_type,
    ).order_by("date_valid_from", "id").values_list("object_id", flat=True)
    pks = []
    for object_id in object_ids:
        if str(object_id).isdigit() and int(object_id) not in pks:
            pks.append(int(object_id))
    return pks


def align_business_access_tables(core_user, link_types=None, audit_user_id=None):
    """
    Align the dedicated tables on the links of `core_user`, for the credentials in
    `link_types` (all of them when None).
    """
    from core.apps import CLAIM_ADMIN_UBA_LINK_TYPE, ENROLMENT_UBA_LINK_TYPE

    if core_user is None:
        return
    if link_types is None or CLAIM_ADMIN_UBA_LINK_TYPE in link_types:
        align_claim_admin_with_business_access(core_user, audit_user_id=audit_user_id)
    if link_types is None or ENROLMENT_UBA_LINK_TYPE in link_types:
        align_officer_villages_with_business_access(core_user, audit_user_id=audit_user_id)


def _identity(core_user):
    """Name, email and phone for a claim admin / officer created from a link."""
    i_user = core_user.i_user
    return {
        "last_name": (i_user.last_name if i_user else None) or core_user.username,
        "other_names": (i_user.other_names if i_user else None) or "",
        "email": i_user.email if i_user else None,
        "phone": i_user.phone if i_user else None,
    }


def _forget_flags(core_user):
    from core.cache_control import invalidate_claim_admin, invalidate_officer

    login_name = core_user.i_user.login_name if core_user.i_user else core_user.username
    invalidate_claim_admin(login_name)
    invalidate_officer(login_name)


def align_claim_admin_with_business_access(core_user, audit_user_id=None):
    """
    Derive the claim administrator's health facility from the CLAIM_ADMIN links.

    No valid link: nothing to derive, the claim admin entry is left untouched (removing
    the last link does not end the claim admin). No claim admin yet: link the live claim
    admin coded like the user, or create one, on the first linked health facility. A
    claim admin already there keeps its health facility when it is one of the linked
    ones, otherwise moves to the first linked one.

    Never assigns a role: attaching a health facility must not pull the claim admin role
    onto the user, that coupling is what UBA removes.
    """
    from core.apps import CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL

    hf_ids = business_access_object_pks(core_user, CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL)
    if not hf_ids:
        return None
    try:
        claim_admin_class = apps.get_model("core", "ClaimAdmin")
    except LookupError:
        return None

    claim_admin = core_user.claim_admin
    if claim_admin is not None and claim_admin.validity_to is not None:
        claim_admin = None
    if claim_admin is None:
        claim_admin = claim_admin_class.objects.filter(
            code=core_user.username, validity_to__isnull=True
        ).first()
    if claim_admin is not None and claim_admin.health_facility_id in hf_ids:
        if core_user.claim_admin_id != claim_admin.id:
            core_user.claim_admin = claim_admin
            core_user.save()
            _forget_flags(core_user)
        return claim_admin

    if claim_admin is None:
        identity = _identity(core_user)
        claim_admin = claim_admin_class(
            code=core_user.username,
            last_name=identity["last_name"],
            other_names=identity["other_names"],
            email_id=identity["email"],
            phone=identity["phone"],
            has_login=True,
            audit_user_id=audit_user_id,
        )
    else:
        claim_admin.save_history()
        if audit_user_id is not None:
            claim_admin.audit_user_id = audit_user_id
    claim_admin.health_facility_id = hf_ids[0]
    claim_admin.save()
    if core_user.claim_admin_id != claim_admin.id:
        core_user.claim_admin = claim_admin
        core_user.save()
    _forget_flags(core_user)
    return claim_admin


def _district_of(location_id):
    """The district above a village, the location an officer record carries."""
    location_class = apps.get_model("location", "Location")
    location = location_class.objects.filter(id=location_id).first()
    seen = 0
    while location is not None and location.type != DISTRICT_LOCATION_TYPE and seen < 10:
        location = location.parent
        seen += 1
    return location.id if location is not None else None


def align_officer_villages_with_business_access(core_user, audit_user_id=None):
    """
    Derive the enrolment officer's villages (OfficerVillage) from the ENROLMENT links.

    Mirrors `align_claim_admin_with_business_access`: no valid link leaves the officer
    untouched. Otherwise the officer (the one of the user, else the live one coded like
    the user, else a new one located in the district of the first linked village) gets
    exactly the linked villages: the ones no longer linked are expired, the missing ones
    added. Never assigns a role.
    """
    from core.apps import ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL
    from core.models import Officer

    village_ids = business_access_object_pks(core_user, ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL)
    if not village_ids:
        return None
    try:
        officer_village_class = apps.get_model("location", "OfficerVillage")
    except LookupError:
        return None

    officer = core_user.officer
    if officer is not None and officer.validity_to is not None:
        officer = None
    if officer is None:
        officer = Officer.objects.filter(code=core_user.username, validity_to__isnull=True).first()
    if officer is None:
        identity = _identity(core_user)
        officer = Officer(
            code=core_user.username,
            last_name=identity["last_name"],
            other_names=identity["other_names"],
            email=identity["email"],
            phone=identity["phone"],
            location_id=_district_of(village_ids[0]),
            has_login=True,
            audit_user_id=audit_user_id if audit_user_id is not None else -1,
        )
        officer.save()
    if core_user.officer_id != officer.id:
        core_user.officer = officer
        core_user.save()

    current = officer_village_class.objects.filter(officer=officer, validity_to__isnull=True)
    current_ids = set(current.values_list("location_id", flat=True))
    stale = current_ids - set(village_ids)
    if stale:
        current.filter(location_id__in=stale).update(validity_to=datetime.now())
    for village_id in village_ids:
        if village_id not in current_ids:
            officer_village_class.objects.create(
                officer=officer,
                location_id=village_id,
                audit_user_id=audit_user_id if audit_user_id is not None else -1,
            )
    _forget_flags(core_user)
    return officer
