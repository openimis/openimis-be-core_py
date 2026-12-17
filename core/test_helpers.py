from functools import lru_cache

from core.models import (
    Officer,
    InteractiveUser,
    User,
    TechnicalUser,
    Language,
    Role,
    RoleRight,
    UserBusinessAccess,
)
from django.core.cache import cache
from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase
from core.models.user import ClaimAdmin
from core.services.userServices import (
    create_or_update_officer_villages,
)
from core.services import create_or_update_user_roles
from core.utils import collect_all_gql_permissions, set_current_user, clear_history_context, clear_current_user
from django.core.cache import caches
from location.models import Location
from location.test_helpers import create_test_health_facility
from uuid import uuid4
import datetime
from django.core.exceptions import ValidationError


def create_test_language(code="en", name="English", sort_order=1, custom_props=None):
    """
    Create a test language in the database.

    Args:
        code: Language code (primary key)
        name: Language name
        sort_order: Sort order for the language
        custom_props: Additional properties for the language

    Returns:
        Language object
    """
    if custom_props is None:
        custom_props = {}
    else:
        custom_props = {k: v for k, v in custom_props.items() if hasattr(Language, k)}

    # Check if language already exists
    existing_language = Language.objects.filter(code=code).first()
    if existing_language:
        return existing_language

    # Create new language
    language_data = {
        "code": code,
        "name": name,
        "sort_order": sort_order,
        **custom_props,
    }

    return Language.objects.create(**language_data)


def create_test_officer(valid=True, custom_props=None, villages=[]):
    if custom_props is None:
        custom_props = {}
    else:
        custom_props = {k: v for k, v in custom_props.items() if hasattr(Officer, k)}

    code = custom_props.pop("code", None)
    uuid = custom_props.pop("uuid", None)
    qs_eo = Officer.objects
    eo = None
    code = code or "TSTOFF"
    data = {
        "code": code,
        "uuid": uuid,
        "last_name": "Officer",
        "other_names": "Test",
        "validity_to": None if valid else "2019-06-01",
        "audit_user_id": -1,
        "phone": "0000110100",
        **custom_props,
    }

    eo = None
    if uuid:
        qs_eo = qs_eo.filter(uuid=uuid)
    elif code:
        qs_eo = qs_eo.filter(code=code)

    if code or uuid:
        eo = qs_eo.first()
    if eo:
        data["uuid"] = eo.uuid
        eo.update(**data)
    else:
        data["uuid"] = uuid4()
        eo = Officer.objects.create(**data)

    if not villages:
        villages == Location.objects.filter(*Location.filter_validity(), type="V").first()
    if eo:
        _ = create_or_update_officer_villages(eo, [v.id for v in villages], 1)
        return eo


ADMIN_ROLE_NAME = "IMIS Administrator"


def _is_admin_role(role_ids):
    """True if any of these role ids is the administrator role.

    Matched on the name, in one query: resolving the role object would build
    and re-sync its whole right list, on a path every test user goes through.
    """
    return Role.objects.filter(
        id__in=[getattr(r, "id", r) for r in role_ids],
        name=ADMIN_ROLE_NAME,
        *Role.filter_validity(),
    ).exists()


def create_test_interactive_user(
    username="TestInteractiveTest",
    password="admin123",
    roles=None,
    custom_props=None,
    **kwargs
):
    if custom_props is None:
        custom_props = {}
    clear_current_user()
    clear_history_context()
    caches["default"].clear()
    user_field_names = {
        f.name for f in User._meta.get_fields()
        if getattr(f, "concrete", False) and not f.many_to_many
    }
    user_props = {k: v for k, v in custom_props.items() if k in user_field_names}
    iuser_props = {
        k: v for k, v in custom_props.items()
        if hasattr(InteractiveUser, k) and k not in ['is_staff', 'is_superuser']
    }
    # Handle language field specially - convert code to Language instance
    if "language" in iuser_props:
        language_value = iuser_props["language"]
        if isinstance(language_value, str):
            iuser_props["language"] = create_test_language(code=language_value)
        # If it's already a Language instance, keep it as is
    elif "language_id" in iuser_props:
        language_code = iuser_props["language_id"]
        iuser_props["language"] = create_test_language(code=language_code)
        del iuser_props["language_id"]
    if roles is None:
        # Create a test role with default permissions instead of hardcoded role IDs
        roles = [create_admin_role().id]
    # An administrator is a stored superuser. Asking this helper for the
    # administrator role used to be enough on its own, because IsSystem=64
    # made its holder one; the label is inert now, so the flag has to be set
    # here for the helper to still hand back an administrator. An explicit
    # `is_superuser` in `custom_props` always wins.
    if "is_superuser" not in user_props and _is_admin_role(roles):
        user_props["is_superuser"] = True
    user = None
    i_user = InteractiveUser.objects.filter(login_name=username, *InteractiveUser.filter_validity()).first()

    if i_user:
        # Update existing i_user with custom props
        if iuser_props:
            for key, value in iuser_props.items():
                setattr(i_user, key, value)
        try:
            i_user.save()
        except ValidationError:
            # unchanged
            pass
        user = User.objects.filter(i_user=i_user, *User.filter_validity()).first()
        # Update existing user if found and if there are custom props for User model
        if not user:
            user = User.objects.filter(username=username, *User.filter_validity()).first()
            if user:
                user.i_user = i_user
        if user:
            if user_props:
                for key, value in user_props.items():
                    setattr(user, key, value)
                user.save(silent=True)
    else:
        user = User.objects.filter(
            username=username, *User.filter_validity()
        ).first()
        if user and user.i_user:
            i_user = user.i_user
        else:
            i_user = InteractiveUser.objects.create(
                **{
                    "language_id": "en",
                    "last_name": "TestLastName",
                    "other_names": "Test Other Names",
                    "login_name": username,
                    "role_id": roles[0] if roles else None,
                    **iuser_props,
                }
            )

    if not user:
        user = User(
            username=username,
            i_user=i_user,
            **user_props
        )
    try:
        user.save()
    except ValidationError:
        # unchanged
        pass
    i_user.set_password(password, private_key=i_user.private_key)
    try:
        i_user.save()
    except ValidationError:
        # unchanged
        pass

    create_or_update_user_roles(i_user, roles, None)
    cache.clear()
    set_current_user(user)
    return user


def create_test_technical_user(
    username="TestAdminTechnicalTest",
    password="S\\/pe®Pąßw0rd" "",
    staff=False,
    super_user=False,
    custom_tech_user_props=None,
    custom_core_user_props=None,
):
    # Not `={}`: these were mutated in place, so one caller's password leaked
    # into the next call's lookup through the shared default.
    custom_tech_user_props = custom_tech_user_props or {}
    custom_core_user_props = custom_core_user_props or {}
    t_user, t_user_created = TechnicalUser.objects.get_or_create(
        **{
            "username": username,
            "email": "test_tech_user@openimis.org",
            "is_staff": staff,
            "is_superuser": super_user,
            **(custom_tech_user_props),
        }
    )
    # Hashed, not stored raw: passing password= into get_or_create wrote the
    # plaintext into the column, so check_password failed for every user this
    # built. save() is what binds the core User.
    t_user.set_password(password)
    t_user.save()
    # Just for safety and retrieving the User because TechnicalUser will automatically create its User
    core_user, core_user_created = User.objects.get_or_create(
        username=username, t_user=t_user, **(custom_core_user_props)
    )
    return core_user


def create_test_claim_admin(custom_props=None):
    if custom_props is None:
        custom_props = {}
    from core import datetime

    custom_props = {k: v for k, v in custom_props.items() if hasattr(ClaimAdmin, k)}
    if (
        "health_facility" not in custom_props
        and "health_facility_id" not in custom_props
    ):
        custom_props["health_facility"] = create_test_health_facility(
            code=None, location_id=None
        )

    code = custom_props.pop("code", "TST-CA")
    uuid = custom_props.pop("uuid", uuid4())
    ca = None
    qs_ca = ClaimAdmin.objects
    data = {
        "code": code,
        "uuid": uuid,
        "last_name": "LastAdmin",
        "other_names": "JoeAdmin",
        "email_id": "joeadmin@lastadmin.com",
        "phone": "+12027621401",
        "has_login": False,
        "audit_user_id": 1,
        "validity_from": datetime.datetime(2019, 6, 1),
        **custom_props,
    }
    if code:
        qs_ca = qs_ca.filter(code=code)
    if uuid:
        qs_ca = qs_ca.filter(uuid=uuid)

    if code or uuid:
        ca = qs_ca.first()
    if ca:
        data["uuid"] = ca.uuid
        ca.objects.update(**data)
        return ca
    else:
        return ClaimAdmin.objects.create(**data)


def compare_dicts(dict1, dict2):
    def recursive_compare(obj1, obj2):
        if isinstance(obj1, dict) and isinstance(obj2, dict):
            # Check keys
            if set(obj1.keys()) != set(obj2.keys()):
                return False

            # Recursively compare values
            for key in obj1.keys():
                if not recursive_compare(obj1[key], obj2[key]):
                    return False

            return True
        elif isinstance(obj1, list) and isinstance(obj2, list):
            # Check list length
            if len(obj1) != len(obj2):
                return False

            # Recursively compare list elements
            for item1, item2 in zip(obj1, obj2):
                if not recursive_compare(item1, item2):
                    return False

            return True
        elif (
            isinstance(obj1, (float, int))
            or (isinstance(obj1, str) and obj1.isnumeric())
            and isinstance(obj2, (float, int))
            or (isinstance(obj2, str) and obj2.isnumeric())
        ):
            # Compare floating-point numbers with a tolerance for decimal precision
            return round(float(obj1), 2) == round(float(obj2), 2)

        # Compare other types directly
        return obj1 == obj2

    return recursive_compare(dict1, dict2)


def AssertMutation(test_obj, mutation_uuid, token):
    return openIMISGraphQLTestCase().get_mutation_result(mutation_uuid, token)


class LogInHelper:
    def __init__(self):
        self.test_user_name = "Admin"
        self.test_user_password = "TestPasswordTest2@"
        self.test_data_user = {
            "username": self.test_user_name,
            "last_name": self.test_user_name,
            "password": self.test_user_password,
            "other_names": self.test_user_name,
            "user_types": "INTERACTIVE",
            "language": "en"
        }

    def get_or_create_user_api(self, **kwargs):
        return create_test_interactive_user(**kwargs)


def resolve_perm_right_ids(perm_names):
    """Resolve DEFAULT_CFG permission names to integer right IDs."""
    permissions_dict = collect_all_gql_permissions()
    flat_perms = {}
    for app_perms in permissions_dict.values():
        for perm_name, perm_ids in app_perms.items():
            flat_perms[perm_name] = perm_ids

    right_ids = []
    for perm_name in perm_names:
        if perm_name not in flat_perms:
            raise Exception(f"Permission {perm_name} not found")
        right_ids.extend(int(pid) for pid in flat_perms[perm_name])
    return list(set(right_ids))


def _sync_role_rights(role, right_ids):
    existing = set(
        RoleRight.objects.filter(role=role, *RoleRight.filter_validity()).values_list(
            "right_id", flat=True
        )
    )
    desired = set(int(rid) for rid in right_ids)
    if existing == desired:
        return
    RoleRight.objects.filter(role=role).delete()
    now = datetime.datetime.now()
    for right_id in desired:
        RoleRight.objects.create(
            role=role,
            right_id=right_id,
            audit_user_id=-1,
            validity_from=now,
        )
    cache.clear()


# The helpers below stand in for the roles the SHI fixture ships. The
# `is_system` value they carry is the legacy `tblRole.IsSystem` label, kept so
# the rows look like the fixture's; it grants nothing. Rights come from the
# declared permissions passed to `create_test_role`, and nothing in the access
# path reads `is_system` any more - see `InteractiveUser.is_imis_admin`.
#
# The fixture's full catalogue, for reference: 1 Enrolment Officer, 2 Manager,
# 4 Accountant, 8 Clerk, 16 Medical Officer, 32 Scheme Administrator,
# 64 LOCAL Administrator, 128 Receptionist, 256 Claim Administrator,
# 512 Claim Contributor, 524288 HF Administrator, 1048576 Offline
# Administrator. Claim Contributor and Offline Administrator have no helper:
# no test needed one, and an unused factory is one more thing to keep true.


def create_enrolment_officer_role():
    """
    Create the Enrolment Officer role with specific permissions.
    This role should have permissions for insuree, location, product, and policy management.
    """
    enrolment_officer_perms = [
        "gql_query_report_perms",
        "gql_query_insuree_perms",
        "gql_query_insurees_perms",
        "gql_query_insuree_inquire_perms",
        "gql_mutation_update_insurees_perms",
        "gql_mutation_create_insurees_perms",
        "gql_mutation_delete_insurees_perms",
        "gql_query_locations_perms",
        "gql_query_products_perms",
        "gql_query_policies_perms",
        "gql_mutation_create_policies_perms",
        "gql_mutation_edit_policies_perms",
        "gql_mutation_renew_policies_perms",
        "gql_mutation_suspend_policies_perms",
        "gql_mutation_delete_policies_perms",
        "gql_query_premiums_perms",
        "gql_mutation_create_premiums_perms",
        "gql_mutation_update_premiums_perms",
        "gql_mutation_delete_premiums_perms",
        "gql_query_payers_perms",
    ]
    return create_test_role(perm_names=enrolment_officer_perms, name="EnrolmentOfficer", is_system=1)


def create_claim_admin_role():
    """
    Create the Claim Admin role with specific permissions.
    This role should have permissions for policy, search insuree, read policy,
    create update search HF claims with medical service and item.
    """
    claim_admin_perms = [
        "gql_query_locations_perms",
        "gql_query_policies_perms",
        "gql_query_insuree_perms",
        "gql_query_insurees_perms",
        "gql_query_insuree_inquire_perms",
        "gql_mutation_create_claims_perms",
        "gql_mutation_update_claims_perms",
        "gql_query_claims_perms",
        "gql_mutation_load_claims_perms",
        "gql_mutation_restore_claims_perms",
        "gql_mutation_delete_claims_perms",
        "gql_query_health_facilities_perms",
        "gql_query_medical_services_perms",
        "gql_query_medical_items_perms",
    ]
    return create_test_role(perm_names=claim_admin_perms, name="ClaimAdministrator", is_system=256)


def create_test_role(perm_names=[], name=None, is_system=0, is_blocked=False, custom_props=None):
    """
    Create a test role with permissions specified by name as they appear in the module DEFAULT config.

    Args:
        perm_names: List of permission names (e.g., ["gql_query_roles_perms", "gql_mutation_create_roles_perms"])
        name: Optional role name, defaults to "TestRole"
        is_system: System role flag (default 0 for non-system)
        is_blocked: Whether role is blocked (default False)
        custom_props: Additional properties for the role

    Returns:
        Role object
    """
    if custom_props is None:
        custom_props = {}
    else:
        custom_props = {k: v for k, v in custom_props.items() if hasattr(Role, k)}

    if name is None:
        name = "TestRole"

    existing_role = Role.objects.filter(name=name, *Role.filter_validity()).first()
    if existing_role:
        if perm_names:
            _sync_role_rights(existing_role, resolve_perm_right_ids(perm_names))
        return existing_role

    right_ids = resolve_perm_right_ids(perm_names) if perm_names else []
    role_data = {
        "name": name,
        "is_system": is_system,
        "is_blocked": is_blocked,
        "audit_user_id": -1,
        "validity_from": datetime.datetime.now(),
        **custom_props,
    }

    role = Role.objects.create(**role_data)
    cache.clear()
    _sync_role_rights(role, right_ids)
    return role


@lru_cache(maxsize=1)
def all_declared_perm_names():
    """Every ``*_perms`` name the installed modules declare.

    Cached: the declarations are fixed once every ``AppConfig.ready()`` has
    run, and this is on the path of every test user the helpers build.
    """
    names = set()
    for app_perms in collect_all_gql_permissions().values():
        names.update(app_perms)
    return tuple(sorted(names))


def create_admin_role(name=ADMIN_ROLE_NAME, is_system=0, is_blocked=False, custom_props=None):
    """The administrator role, carrying every right the modules declare.

    It used to be created with no right at all and IsSystem=64, which was
    enough: that label alone made its holders superusers. It no longer does,
    so the role now declares what a seeded administrator role holds - the
    rights are what grants the access, as for any other role.
    """
    return create_test_role(
        list(all_declared_perm_names()),
        name=name,
        is_system=Role.IMIS_ADMINISTRATOR,
        is_blocked=is_blocked,
        custom_props=custom_props,
    )


def create_manager_role():
    """
    Create the Manager role with specific permissions.
    This role should have permissions for reports and insuree inquiry.
    """
    manager_perms = [
        "gql_query_report_perms",
        "gql_reports_primary_operational_indicators_claims_perms",
        "gql_reports_derived_operational_indicators_perms",
        "gql_reports_contribution_collection_perms",
        "gql_reports_user_activity_perms",
        "gql_query_insuree_inquire_perms",
    ]
    return create_test_role(perm_names=manager_perms, name="Manager", is_system=2)


def create_accountant_role():
    """
    Create the Accountant role with specific permissions.
    This role should have permissions for families, insurees, policies, premiums, payments, claims, and various reports.
    """
    accountant_perms = [
        "gql_query_report_perms",
        "gql_query_locations_perms",
        "gql_query_families_perms",
        "gql_query_insurees_perms",
        "gql_query_insuree_inquire_perms",
        "gql_query_policies_perms",
        "gql_query_premiums_perms",
        "gql_query_payments_perms",
        "gql_mutation_create_payments_perms",
        "gql_mutation_update_payments_perms",
        "gql_mutation_delete_payments_perms",
        "gql_query_batch_runs_perms",
        "gql_mutation_process_batch_perms",
        "gql_query_claims_perms",
        "gql_mutation_create_claims_perms",
        "gql_mutation_update_claims_perms",
        "gql_mutation_delete_claims_perms",
        "gql_reports_contribution_collection_perms",
        "gql_reports_product_sales_perms",
        "gql_reports_contribution_distribution_perms",
        "gql_reports_payment_category_overview_perms",
        "gql_reports_matching_funds_perms",
        "gql_reports_claim_overview_report_perms",
        "gql_reports_percentage_referrals_perms",
        "gql_reports_families_insurees_overview_perms",
        "gql_reports_pending_insurees_perms",
        "gql_reports_renewals_perms",
        "gql_reports_capitation_payment_perms",
        "gql_reports_rejected_photo_perms",
        "gql_reports_contribution_payment_perms",
        "gql_reports_control_number_assignment_perms",
        "gql_reports_overview_of_commissions_perms",
    ]
    return create_test_role(perm_names=accountant_perms, name="Accountant", is_system=4)


def create_clerk_role():
    """
    Create the Clerk role with specific permissions.
    This role has the same permissions as Enrolment Officer.
    """
    clerk_perms = [
        "gql_query_locations_perms",
        "gql_query_families_perms",
        "gql_mutation_create_families_perms",
        "gql_mutation_update_families_perms",
        "gql_mutation_delete_families_perms",
        "gql_query_insurees_perms",
        "gql_mutation_create_insurees_perms",
        "gql_mutation_update_insurees_perms",
        "gql_mutation_delete_insurees_perms",
        "gql_query_insuree_inquire_perms",
        "gql_query_policies_perms",
        "gql_mutation_create_policies_perms",
        "gql_mutation_edit_policies_perms",
        "gql_mutation_delete_policies_perms",
        "gql_mutation_renew_policies_perms",
        "gql_query_premiums_perms",
        "gql_mutation_create_premiums_perms",
        "gql_mutation_update_premiums_perms",
        "gql_mutation_delete_premiums_perms",
        "gql_query_claims_perms",
        "gql_mutation_deliver_claim_feedback_perms",
    ]
    return create_test_role(perm_names=clerk_perms, name="Clerk", is_system=8)


def create_medical_officer_role():
    """
    Create the Medical Officer role with specific permissions.
    This role should have permissions for claims and claim history reports.
    """
    medical_officer_perms = [
        "gql_query_report_perms",
        "gql_query_policies_perms",
        "gql_query_eligibilities_perms",
        "gql_query_claims_perms",
        "gql_mutation_create_claims_perms",
        "gql_mutation_update_claims_perms",
        "gql_mutation_submit_claims_perms",
        "gql_mutation_select_claim_feedback_perms",
        "gql_mutation_bypass_claim_feedback_perms",
        "gql_mutation_skip_claim_feedback_perms",
        "gql_mutation_deliver_claim_feedback_perms",
        "gql_mutation_select_claim_review_perms",
        "gql_mutation_bypass_claim_review_perms",
        "gql_mutation_skip_claim_review_perms",
        "gql_mutation_deliver_claim_review_perms",
        "gql_mutation_process_claims_perms",
        "gql_reports_claim_history_report_perms",
    ]
    return create_test_role(perm_names=medical_officer_perms, name="MedicalOfficer", is_system=16)


def create_scheme_admin_role():
    """
    Create the Scheme Administrator role with extensive permissions.
    This role has broad access to most modules.
    """
    scheme_admin_perms = [
        "gql_query_insuree_inquire_perms",
        "gql_query_locations_perms",
        "gql_query_health_facilities_perms",
        "gql_mutation_create_locations_perms",
        "gql_mutation_edit_locations_perms",
        "gql_mutation_delete_locations_perms",
        "gql_mutation_move_location_perms",
        "gql_mutation_create_region_locations_perms",
        "gql_mutation_create_health_facilities_perms",
        "gql_mutation_edit_health_facilities_perms",
        "gql_mutation_delete_health_facilities_perms",
        "gql_query_medical_items_perms",
        "gql_query_medical_services_perms",
        "gql_mutation_medical_items_add_perms",
        "gql_mutation_medical_items_update_perms",
        "gql_mutation_medical_items_delete_perms",
        "gql_mutation_medical_services_add_perms",
        "gql_mutation_medical_services_update_perms",
        "gql_mutation_medical_services_delete_perms",
        "gql_query_pricelists_medical_items_perms",
        "gql_mutation_pricelists_medical_items_add_perms",
        "gql_mutation_pricelists_medical_items_update_perms",
        "gql_mutation_pricelists_medical_items_delete_perms",
        "gql_mutation_pricelists_medical_items_duplicate_perms",
        "gql_query_pricelists_medical_services_perms",
        "gql_mutation_pricelists_medical_services_add_perms",
        "gql_mutation_pricelists_medical_services_update_perms",
        "gql_mutation_pricelists_medical_services_delete_perms",
        "gql_mutation_pricelists_medical_services_duplicate_perms",
        "gql_query_products_perms",
        "gql_mutation_products_add_perms",
        "gql_mutation_products_edit_perms",
        "gql_mutation_products_delete_perms",
        "gql_mutation_products_duplicate_perms",
        "gql_query_insurees_perms",
        "gql_query_families_perms",
        "gql_query_insuree_policy_perms",
        "gql_mutation_create_families_perms",
        "gql_mutation_update_families_perms",
        "gql_mutation_delete_families_perms",
        "gql_mutation_create_insurees_perms",
        "gql_mutation_update_insurees_perms",
        "gql_mutation_delete_insurees_perms",
        "gql_query_policies_perms",
        "gql_query_policies_by_insuree_perms",
        "gql_query_policies_by_family_perms",
        "gql_query_eligibilities_perms",
        "gql_mutation_create_policies_perms",
        "gql_mutation_renew_policies_perms",
        "gql_mutation_edit_policies_perms",
        "gql_mutation_suspend_policies_perms",
        "gql_mutation_delete_policies_perms",
        "gql_query_premiums_perms",
        "gql_mutation_create_premiums_perms",
        "gql_mutation_update_premiums_perms",
        "gql_mutation_delete_premiums_perms",
        "gql_query_payers_perms",
        "gql_mutation_payer_add_perms",
        "gql_mutation_payer_update_perms",
        "gql_mutation_payer_delete_perms",
        "gql_query_payments_perms",
        "gql_mutation_create_payments_perms",
        "gql_mutation_update_payments_perms",
        "gql_mutation_delete_payments_perms",
        "gql_query_claims_perms",
        "gql_mutation_create_claims_perms",
        "gql_mutation_update_claims_perms",
        "gql_mutation_load_claims_perms",
        "gql_mutation_submit_claims_perms",
        "gql_mutation_select_claim_feedback_perms",
        "gql_mutation_bypass_claim_feedback_perms",
        "gql_mutation_skip_claim_feedback_perms",
        "gql_mutation_deliver_claim_feedback_perms",
        "gql_mutation_select_claim_review_perms",
        "gql_mutation_bypass_claim_review_perms",
        "gql_mutation_skip_claim_review_perms",
        "gql_mutation_deliver_claim_review_perms",
        "gql_mutation_process_claims_perms",
        "gql_mutation_restore_claims_perms",
        "gql_mutation_delete_claims_perms",
        "claim_print_perms",
        "gql_query_batch_runs_perms",
        "gql_mutation_process_batch_perms",
        "gql_reports_capitation_payment_perms",
        "account_preview_perms",
        "registers_perms",
        "registers_diagnoses_perms",
        "registers_health_facilities_perms",
        "registers_locations_perms",
        "registers_items_perms",
        "registers_services_perms",
        "extracts_master_data_perms",
        "extracts_officer_feedbacks_perms",
        "extracts_officer_renewals_perms",
        "extracts_phone_extract_perms",
        "extracts_upload_claims_perms",
        "gql_query_report_perms",
        "gql_reports_primary_operational_indicator_policies_perms",
        "gql_reports_primary_operational_indicators_claims_perms",
        "gql_reports_derived_operational_indicators_perms",
        "gql_reports_contribution_collection_perms",
        "gql_reports_product_sales_perms",
        "gql_reports_contribution_distribution_perms",
        "gql_reports_user_activity_perms",
        "gql_reports_enrolment_performance_indicators_perms",
        "gql_reports_status_of_register_perms",
        "gql_reports_insuree_without_photos_perms",
        "gql_reports_payment_category_overview_perms",
        "gql_reports_matching_funds_perms",
        "gql_reports_claim_overview_report_perms",
        "gql_reports_percentage_referrals_perms",
        "gql_reports_families_insurees_overview_perms",
        "gql_reports_pending_insurees_perms",
        "gql_reports_renewals_perms",
        "gql_reports_capitation_payment_perms",
        "gql_reports_rejected_photo_perms",
        "gql_reports_contribution_payment_perms",
        "gql_reports_control_number_assignment_perms",
        "gql_reports_overview_of_commissions_perms",
        "gql_reports_claim_history_report_perms",
        "gql_mutation_report_add_perms",
        "gql_mutation_report_edit_perms",
        "gql_mutation_report_delete_perms",
    ]
    return create_test_role(perm_names=scheme_admin_perms, name="SchemeAdministrator", is_system=32)


def create_imis_admin_role():
    """
    Create the IMIS Administrator role with extensive permissions.
    This role has admin-level access including user and role management.
    """
    return create_admin_role()


def create_receptionist_role():
    """
    Create the Receptionist role with specific permissions.
    This role should have permissions for families, insurees, policies, and premiums.
    """
    receptionist_perms = [
        "gql_query_locations_perms",
        "gql_query_families_perms",
        "gql_query_insurees_perms",
        "gql_query_insuree_inquire_perms",
        "gql_query_policies_perms",
        "gql_query_premiums_perms",
    ]
    return create_test_role(perm_names=receptionist_perms, name="Receptionist", is_system=128)


def create_hf_admin_role():
    """
    Create the HF Administrator role with specific permissions.
    This role should have permissions for users, reports, locations, and medical items/services.
    """
    hf_admin_perms = [
        "gql_query_report_perms",
        "gql_query_users_perms",
        "gql_mutation_create_users_perms",
        "gql_mutation_update_users_perms",
        "gql_mutation_delete_users_perms",
        "gql_query_health_facilities_perms",
        "gql_mutation_edit_health_facilities_perms",
        "gql_mutation_delete_health_facilities_perms",
        "gql_query_medical_items_perms",
        "gql_mutation_medical_items_update_perms",
        "gql_query_medical_services_perms",
        "gql_mutation_medical_services_update_perms",
        "gql_query_pricelists_medical_items_perms",
        "gql_mutation_pricelists_medical_items_update_perms",
        "gql_mutation_pricelists_medical_items_delete_perms",
        "gql_query_pricelists_medical_services_perms",
        "gql_mutation_pricelists_medical_services_update_perms",
        "gql_mutation_pricelists_medical_services_delete_perms",
        "gql_reports_capitation_payment_perms",
        "gql_reports_user_activity_perms",
        "gql_reports_status_of_register_perms",
        "gql_reports_overview_of_commissions_perms",
    ]
    return create_test_role(perm_names=hf_admin_perms, name="HFAdministrator", is_system=524288)


def create_right_only_user(username, perm_names, district_codes=None):
    """Interactive user whose only role carries the given permission names."""
    role = create_test_role(perm_names=perm_names or [], name=f"RightOnly_{username}")
    user = create_test_interactive_user(username=username, roles=[role.id])
    if district_codes:
        from location.test_helpers import assign_user_districts
        assign_user_districts(user, district_codes)
    return user


def create_hf_bound_role_user(
    username,
    extra_role,
    health_facility=None,
    with_officer=False,
    villages=None,
    district_codes=None,
):
    """
    CSU HF-bound user: standard ClaimAdministrator plus a custom role that
    looks like claim-admin, with a ClaimAdmin entity attached to an HF.
    """
    ca_role = create_claim_admin_role()
    role_ids = [ca_role.id]
    if extra_role is not None and extra_role.id != ca_role.id:
        role_ids.append(extra_role.id)
    user = create_test_interactive_user(username=username, roles=role_ids)
    ca_props = {"code": f"CA{username}"[:12], "has_login": True}
    if health_facility is not None:
        ca_props["health_facility"] = health_facility
    user.claim_admin = create_test_claim_admin(custom_props=ca_props)
    if with_officer:
        user.officer = create_test_officer(
            villages=villages or [],
            custom_props={"code": f"EO{username}"[:12]},
        )
    user.save(silent=True)
    if district_codes:
        from location.test_helpers import assign_user_districts
        assign_user_districts(user, district_codes)
    return user


def create_role_user(username, role, district_codes=None, officer=None):
    """Interactive user that holds a single (generic or custom) role."""
    user = create_test_interactive_user(username=username, roles=[role.id])
    if officer is not None:
        user.officer = officer
        user.save(silent=True)
    if district_codes:
        from location.test_helpers import assign_user_districts
        assign_user_districts(user, district_codes)
    return user


def create_data_entry_clerk_hf_role():
    """CSU custom role: Data entry clerk HF ("Opérateur de saisie FOSA")."""
    perms = [
        "gql_query_report_perms",
        "gql_query_insurees_perms",
        "gql_query_insuree_perms",
        "gql_query_families_perms",
        "gql_query_insuree_policy_perms",
        "gql_mutation_create_families_perms",
        "gql_mutation_update_families_perms",
        "gql_mutation_create_insurees_perms",
        "gql_mutation_update_insurees_perms",
        "gql_query_policies_perms",
        "gql_query_policies_by_family_perms",
        "gql_query_eligibilities_perms",
        "gql_mutation_create_policies_perms",
        "gql_mutation_renew_policies_perms",
        "gql_mutation_edit_policies_perms",
        "gql_mutation_delete_policies_perms",
        "gql_query_claims_perms",
        "gql_mutation_create_claims_perms",
        "gql_mutation_update_claims_perms",
        "gql_mutation_restore_claims_perms",
        "gql_mutation_delete_claims_perms",
    ]
    return create_test_role(perm_names=perms, name="DataEntryClerkHF", is_system=0)


def create_district_manager_role():
    """CSU custom role: District Manager ("Gestionnaire de District")."""
    perms = [
        "gql_query_report_perms",
        "gql_query_locations_perms",
        "gql_query_health_facilities_perms",
        "gql_query_insurees_perms",
        "gql_query_families_perms",
        "gql_query_insuree_policy_perms",
        "gql_query_claims_perms",
        "gql_mutation_update_claims_perms",
        "gql_mutation_submit_claims_perms",
    ]
    return create_test_role(perm_names=perms, name="DistrictManager", is_system=0)


def create_medical_advisor_role():
    """CSU custom role: Medical Advisor ("Médecin Conseil")."""
    perms = [
        "gql_query_report_perms",
        "gql_query_locations_perms",
        "gql_query_health_facilities_perms",
        "gql_query_medical_items_perms",
        "gql_query_medical_services_perms",
        "gql_query_pricelists_medical_items_perms",
        "gql_query_pricelists_medical_services_perms",
        "gql_query_products_perms",
        "gql_query_insurees_perms",
        "gql_query_insuree_perms",
        "gql_query_families_perms",
        "gql_query_insuree_policy_perms",
        "gql_query_policies_perms",
        "gql_query_policies_by_insuree_perms",
        "gql_query_policies_by_family_perms",
        "gql_query_eligibilities_perms",
        "gql_query_claims_perms",
        "gql_mutation_select_claim_feedback_perms",
        "gql_mutation_bypass_claim_feedback_perms",
        "gql_mutation_deliver_claim_feedback_perms",
        "gql_mutation_select_claim_review_perms",
        "gql_mutation_skip_claim_review_perms",
        "gql_mutation_deliver_claim_review_perms",
    ]
    return create_test_role(perm_names=perms, name="MedicalAdvisor", is_system=0)


def create_raf_role():
    """CSU custom role: RAF / Admin & Finance (applicable rights only)."""
    perms = [
        "gql_query_report_perms",
        "gql_query_locations_perms",
        "gql_query_health_facilities_perms",
        "gql_query_medical_items_perms",
        "gql_query_medical_services_perms",
        "gql_query_pricelists_medical_items_perms",
        "gql_query_pricelists_medical_services_perms",
        "gql_query_products_perms",
        "gql_query_insurees_perms",
        "gql_query_insuree_perms",
        "gql_query_families_perms",
        "gql_query_insuree_policy_perms",
        "gql_query_policies_perms",
        "gql_query_policies_by_insuree_perms",
        "gql_query_policies_by_family_perms",
        "gql_query_eligibilities_perms",
        "gql_query_premiums_perms",
        "gql_query_claims_perms",
    ]
    return create_test_role(perm_names=perms, name="RAFAdminFinance", is_system=0)


def create_monitoring_evaluation_role():
    """CSU custom role: Monitoring and Evaluation ("Suivi & Evaluation")."""
    perms = [
        "gql_query_report_perms",
        "gql_query_locations_perms",
        "gql_query_health_facilities_perms",
        "gql_query_families_perms",
        "gql_query_insuree_policy_perms",
        "gql_query_policies_perms",
        "gql_query_policies_by_insuree_perms",
        "gql_query_policies_by_family_perms",
        "gql_query_eligibilities_perms",
        "gql_query_claims_perms",
        "registers_perms",
        "registers_diagnoses_perms",
        "registers_health_facilities_perms",
        "registers_locations_perms",
        "registers_items_perms",
        "registers_services_perms",
    ]
    return create_test_role(perm_names=perms, name="MonitoringEvaluation", is_system=0)


def mark_deleted(obj):
    """Mark ``obj`` deleted the way its model family does, without side effects.

    Written straight to the row, so no audit copy or history entry is made:
    a test of the validity filter wants exactly one deleted row.
    """
    model = type(obj)
    fields = {f.name for f in model._meta.fields}
    changes = {}
    if "is_deleted" in fields:
        changes["is_deleted"] = True
    if "active" in fields:
        changes["active"] = False
    if "validity_to" in fields:
        changes["validity_to"] = datetime.datetime.now()
    model.objects.filter(pk=obj.pk).update(**changes)
    # update() bypasses save(), so a cached copy would still read as live
    if hasattr(obj, "delete_cache"):
        obj.delete_cache()
    return obj


def assert_row_filters(test, model, queryset, user, live, deleted, default_hides_deleted):
    """The OP-2029 validity contract of ``model.get_queryset``, on two rows.

    ``live`` and ``deleted`` are primary keys inside ``queryset``.
    ``default_hides_deleted`` states what a caller asking for nothing gets
    today, which phase 1 of OP-3317 must not change.
    """
    from core.models.row_filters import Validity

    def pks(**kwargs):
        rows = model.get_queryset(queryset, user, **kwargs)
        return set(rows.values_list("pk", flat=True)) & {live, deleted}

    test.assertEqual({live} if default_hides_deleted else {live, deleted}, pks())
    test.assertEqual({live}, pks(validity=Validity.NOW))
    test.assertEqual({live}, pks(validity=Validity.LIVE))
    test.assertEqual({deleted}, pks(validity=Validity.DELETED_NOW))
    test.assertEqual({live, deleted}, pks(validity=Validity.ALL))


def create_test_role_with_rights(name="TestUbaRole", rights=None, uba_rights=None, custom_props=None):
    """
    A role with its two right bags given as right ids: `rights` are global
    (RoleRight.uba = False), `uba_rights` are only granted on the business objects
    the user is linked to through a UserBusinessAccess row (RoleRight.uba = True).
    """
    role = Role.objects.create(
        **{
            "name": name,
            "is_system": 0,
            "is_blocked": False,
            "audit_user_id": -1,
            **(custom_props or {}),
        }
    )
    for uba, bag in ((False, rights), (True, uba_rights)):
        for right_id in (bag or []):
            RoleRight.objects.create(
                role=role, right_id=int(right_id), uba=uba, audit_user_id=-1,
            )
    cache.clear()
    return role


def create_test_user_business_access(user, business_object, link_type, custom_props=None):
    """
    Link a user to a business object under a credential, `link_type` being a code
    registered through `core.uba_link_types` (not an openIMIS role).
    """
    from django.contrib.contenttypes.models import ContentType

    return UserBusinessAccess.objects.create(
        **{
            "user": user,
            "link_type": link_type,
            "content_type": ContentType.objects.get_for_model(business_object),
            "object_id": str(business_object.pk),
            **(custom_props or {}),
        }
    )
