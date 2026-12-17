"""
UBA data: the administration rights, and the links matching what already exists.

1. Grant the UBA rights to every role that already administers users (below).
2. Backfill the health insurance links (`backfill_*` further down): CLAIM_ADMIN from the
   health facility of each claim admin, ENROLMENT from the villages of each enrolment
   officer.

Managing the links of a user is part of administering that user, so a role holding a user
right gets the matching UBA one: whoever can search users can search their links, whoever
can create users can create links, and so on.

The rights land in the **global** bag (`uba=False`): administering the links is an ordinary
global action, it is not itself scoped to a business object.
"""
from django.db import migrations
from django.db.models import Q

# user right -> UBA administration right, see core.apps.DJANGO_PERMS ("userBusinessAccess")
USER_TO_UBA_RIGHT = {
    121701: 122501,  # query
    121702: 122502,  # create
    121703: 122503,  # update
    121704: 122504,  # delete
}


def add_uba_rights(apps, schema_editor):
    role_right_model = apps.get_model("core", "RoleRight")

    valid = role_right_model.objects.filter(validity_to__isnull=True)
    # (role_id, right_id) already present in the global bag, so the run is idempotent
    existing = set(valid.filter(uba=False).values_list("role_id", "right_id"))

    rows = []
    for role_id, user_right, audit_user_id in valid.filter(
        right_id__in=USER_TO_UBA_RIGHT.keys(), uba=False
    ).values_list("role_id", "right_id", "audit_user_id"):
        uba_right = USER_TO_UBA_RIGHT[user_right]
        if (role_id, uba_right) in existing:
            continue
        existing.add((role_id, uba_right))
        rows.append(
            role_right_model(
                role_id=role_id,
                right_id=uba_right,
                uba=False,
                audit_user_id=audit_user_id,
            )
        )

    if rows:
        role_right_model.objects.bulk_create(rows, batch_size=1000)


def remove_uba_rights(apps, schema_editor):
    role_right_model = apps.get_model("core", "RoleRight")
    role_right_model.objects.filter(
        right_id__in=USER_TO_UBA_RIGHT.values(), uba=False
    ).delete()




# --- 2. backfill of the CLAIM_ADMIN / ENROLMENT links -----------------------------------
#
# A one way seeding: every user whose claim admin works for a health facility gets a
# CLAIM_ADMIN link on it (else the health facility of their interactive user), and every
# valid OfficerVillage of their enrolment officer becomes an ENROLMENT link. From here on
# the direction is reversed, links being written through core.services.uba_services,
# which derives the claim admin and the officer villages from them. The dedicated tables
# stay in place and are still read; nothing changes for them.
#
# Idempotent: a link already there (active, same user, type and object) is not added
# again. Rows are bulk inserted through the historical model, so the backfill itself
# writes no HistoricalUserBusinessAccess entry.
#
# The reverse is a no-op: once migrated, links are written by people, and the backfilled
# ones cannot be told from them. Re-applying adds nothing.
#
# Plain ORM: unlike the Cameroon fork, develop's migration state does carry
# ClaimAdmin.health_facility (core 0032) and OfficerVillage.officer / .location
# (location 0014), so no raw SQL is needed.

CLAIM_ADMIN_UBA_LINK_TYPE = "CLAIM_ADMIN"
ENROLMENT_UBA_LINK_TYPE = "ENROLMENT"
BATCH_SIZE = 1000


def _model(apps, app_label, model_name):
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _content_type(apps, app_label, model_name):
    """
    The ContentType of `app_label.model_name`, None when that model is not installed.
    get_or_create: on a fresh database the contenttypes post_migrate hook has not run
    yet, and django reuses the row created here.
    """
    if _model(apps, app_label, model_name) is None:
        return None
    content_type_model = apps.get_model("contenttypes", "ContentType")
    content_type, _ = content_type_model.objects.get_or_create(
        app_label=app_label, model=model_name.lower()
    )
    return content_type


def _live_users(apps):
    """Users not deleted: deletion is recorded on the interactive user, if any."""
    user_model = apps.get_model("core", "User")
    return user_model.objects.filter(
        Q(i_user__isnull=True) | Q(i_user__active=True, i_user__validity_to__isnull=True)
    )


def _insert_links(apps, link_type, content_type, pairs):
    """Add the (user_id, object_pk) links not there yet."""
    business_access_model = apps.get_model("core", "UserBusinessAccess")
    existing = set(
        business_access_model.objects.filter(
            link_type=link_type, content_type=content_type, active=True
        ).values_list("user_id", "object_id")
    )
    rows = []
    for user_id, object_pk in pairs:
        key = (user_id, str(object_pk))
        if key in existing:
            continue
        existing.add(key)
        rows.append(
            business_access_model(
                user_id=user_id,
                link_type=link_type,
                content_type=content_type,
                object_id=str(object_pk),
            )
        )
    if rows:
        business_access_model.objects.bulk_create(rows, batch_size=BATCH_SIZE)
    return len(rows)


def backfill_claim_admin_links(apps, schema_editor):
    """One CLAIM_ADMIN link per user, on the health facility the user works for."""
    content_type = _content_type(apps, "location", "HealthFacility")
    if content_type is None:
        return
    pairs = []
    users = _live_users(apps).values_list(
        "id",
        "claim_admin__health_facility_id",
        "claim_admin__validity_to",
        "i_user__health_facility_id",
    )
    for user_id, ca_hf_id, ca_validity_to, i_hf_id in users.iterator(chunk_size=BATCH_SIZE):
        # mirrors User.get_health_facility(): the claim admin wins over the interactive user
        hf_id = ca_hf_id if ca_hf_id and ca_validity_to is None else i_hf_id
        if hf_id:
            pairs.append((user_id, hf_id))
    _insert_links(apps, CLAIM_ADMIN_UBA_LINK_TYPE, content_type, pairs)


def backfill_enrolment_links(apps, schema_editor):
    """One ENROLMENT link per valid village of the user's enrolment officer."""
    content_type = _content_type(apps, "location", "Location")
    officer_village_model = _model(apps, "location", "OfficerVillage")
    if content_type is None or officer_village_model is None:
        return
    users_by_officer = {}
    for user_id, officer_id in _live_users(apps).filter(
        officer__isnull=False, officer__validity_to__isnull=True
    ).values_list("id", "officer_id"):
        users_by_officer.setdefault(officer_id, []).append(user_id)
    if not users_by_officer:
        return
    pairs = []
    villages = officer_village_model.objects.filter(
        validity_to__isnull=True,
        location__isnull=False,
        officer_id__in=list(users_by_officer),
    ).order_by("id").values_list("officer_id", "location_id")
    for officer_id, location_id in villages.iterator(chunk_size=BATCH_SIZE):
        for user_id in users_by_officer.get(officer_id, ()):
            pairs.append((user_id, location_id))
    _insert_links(apps, ENROLMENT_UBA_LINK_TYPE, content_type, pairs)


class Migration(migrations.Migration):

    dependencies = [
        ('contenttypes', '0002_remove_content_type_name'),
        # OfficerVillage.officer / .location in the migration state
        ('location', '0014_add_missing_fields_to_django_scheme'),
        ('core', '0042_uba_schema'),
    ]

    operations = [
        migrations.RunPython(add_uba_rights, remove_uba_rights),
        migrations.RunPython(backfill_claim_admin_links, migrations.RunPython.noop),
        migrations.RunPython(backfill_enrolment_links, migrations.RunPython.noop),
    ]
