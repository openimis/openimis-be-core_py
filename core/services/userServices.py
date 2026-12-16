import logging
from time import time
from gettext import gettext as _

from django.apps import apps
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail, BadHeaderError
from django.template import loader
from django.utils.http import urlencode
from core.cache_control import cache_delete, invalidate_user_rights
from core.apps import CoreConfig
from core.auth import revocation
from core.models.user import User, InteractiveUser, Officer, UserRole, UserManager
from core.validation.obligatoryFieldValidation import (
    validate_payload_for_obligatory_fields,
)
from django.contrib.auth import authenticate, login
from django.db import transaction
from rest_framework.exceptions import AuthenticationFailed, ParseError
from django.db.models import Q

logger = logging.getLogger(__file__)


def create_or_update_interactive_user(user_id, data, user_maker, connected):
    admin = User.objects.filter(i_user_id=1).first()
    if not admin:
        User.objects.create(username="Admin", i_user_id=1)
    i_fields = {
        "username": "login_name",
        "other_names": "other_names",
        "last_name": "last_name",
        "phone": "phone",
        "email": "email",
        "language": "language_id",
        "health_facility_id": "health_facility_id",

    }
    data_subset = {v: data.get(k) for k, v in i_fields.items()}
    data_subset["is_associated"] = connected
    has_default_rows_per_page = "default_rows_per_page" in data
    default_rows_per_page = data.get("default_rows_per_page", None)
    if user_id:
        # TODO we might want to update a user that has been deleted. Use Legacy ID ?
        i_user = InteractiveUser.objects.filter(
            validity_to__isnull=True, user__id=user_id
        ).first()
        if i_user.validity_to is not None and i_user.validity_to:
            raise ValidationError(_("core.user.edit_historical_data_error"))
    else:
        i_user = InteractiveUser.objects.filter(
            validity_to__isnull=True, login_name=data_subset["login_name"]
        ).first()
    if i_user:
        i_user.save_history()
        [setattr(i_user, k, v) for k, v in data_subset.items()]
        if "password" in data:
            i_user.set_password(data["password"])
        created = False
    else:
        i_user = InteractiveUser(**data_subset)
        if "password" in data:
            i_user.set_password(data["password"])
        else:
            # No password provided for creation, will have to be set later.
            i_user.stored_password = CoreConfig.locked_user_password_hash
        created = True
    if has_default_rows_per_page:
        json_ext = i_user.json_ext if isinstance(i_user.json_ext, dict) else {}
        json_ext["default_rows_per_page"] = default_rows_per_page
        i_user.json_ext = json_ext

    # silent: roles, districts and officer villages live in other tables, so a
    # mutation that only changes those leaves the interactive user untouched
    i_user.save(silent=True)
    create_or_update_user_roles(i_user, data.get("roles", []), user_maker.id_for_audit)
    if "districts" in data:
        create_or_update_user_districts(
            i_user, data["districts"], user_maker.id_for_audit
        )
    cache_delete("cs_InteractiveUserSerializer_" + str(i_user.id))
    return i_user, created


def create_or_update_user_roles(i_user, role_ids, audit_user_id):
    import datetime

    now = datetime.datetime.now()
    UserRole.objects.filter(user=i_user, validity_to__isnull=True).update(
        validity_to=now
    )
    for role_id in role_ids:
        UserRole.objects.create(
            user=i_user, role_id=role_id, audit_user_id=audit_user_id
        )
    invalidate_user_rights(i_user.id)
    cache_delete("cs_InteractiveUserSerializer_" + str(i_user.id))


# TODO move to location module ?
def create_or_update_user_districts(i_user, district_ids, audit_user_id):
    # To avoid a static dependency from Core to Location, we'll dynamically load this class
    user_district_class = apps.get_model("location", "UserDistrict")
    import datetime

    now = datetime.datetime.now()
    user_district_class.objects.filter(user=i_user, validity_to__isnull=True).update(
        validity_to=now
    )
    for district_id in district_ids:
        user_district_class.objects.update_or_create(
            user=i_user,
            location_id=district_id,
            defaults={"validity_to": None, "audit_user_id": audit_user_id},
        )
    cache_delete("q_allowed_locations_" + str(i_user.id))


def create_or_update_officer_villages(officer, village_ids, audit_user_id):
    # To avoid a static dependency from Core to Location, we'll dynamically load this class
    officer_village_class = apps.get_model("location", "OfficerVillage")
    import datetime

    now = datetime.datetime.now()
    officer_village_class.objects.filter(
        officer=officer, validity_to__isnull=True
    ).update(validity_to=now)
    for village_id in village_ids:
        officer_village_class.objects.update_or_create(
            officer=officer,
            location_id=village_id,
            defaults={"validity_to": None, "audit_user_id": audit_user_id},
        )


@validate_payload_for_obligatory_fields(CoreConfig.fields_controls_eo, "data")
def create_or_update_officer(user_id, data, audit_user_id, connected):
    officer_fields = {
        "username": "code",
        "other_names": "other_names",
        "last_name": "last_name",
        "phone": "phone",
        "email": "email",
        "birth_date": "dob",
        "address": "address",
        "works_to": "works_to",
        "location_id": "location_id",
        # TODO veo_code, last_name, other_names, dob, phone
        "substitution_officer_id": "substitution_officer_id",
        "phone_communication": "phone_communication",
    }
    data_subset = {v: data.get(k) for k, v in officer_fields.items()}
    data_subset["audit_user_id"] = audit_user_id
    data_subset["has_login"] = connected
    if user_id:
        # TODO we might want to update a user that has been deleted. Use Legacy ID ?
        officer = Officer.objects.filter(
            validity_to__isnull=True, user__id=user_id
        ).first()
        if officer is not None and officer.validity_to is not None:
            raise ValidationError(_("core.user.edit_historical_data_error"))
    else:
        officer = Officer.objects.filter(
            code=data_subset["code"], validity_to__isnull=True
        ).first()

    if officer:
        officer.save_history()
        [setattr(officer, k, v) for k, v in data_subset.items()]
        created = False
    else:
        officer = Officer(**data_subset)
        created = True

    officer.save()
    if data.get("village_ids"):
        create_or_update_officer_villages(
            officer, data["village_ids"], data_subset["audit_user_id"]
        )
    return officer, created


def create_or_update_claim_admin(user_id, data, audit_user_id, connected):
    ca_fields = {
        "username": "code",
        "other_names": "other_names",
        "last_name": "last_name",
        "phone": "phone",
        "email": "email_id",
        "birth_date": "dob",
        "health_facility_id": "health_facility_id",
    }
    data_subset = {v: data.get(k) for k, v in ca_fields.items()}
    data_subset["audit_user_id"] = audit_user_id
    data_subset["has_login"] = connected
    # Since ClaimAdmin is not in the core module, we have to dynamically load it.
    # If the Claim module is not loaded and someone requests a ClaimAdmin, this will raise an Exception
    claim_admin_class = apps.get_model("core", "ClaimAdmin")
    if user_id:
        # TODO we might want to update a user that has been deleted. Use Legacy ID ?
        claim_admin = claim_admin_class.objects.filter(
            validity_to__isnull=True, user__id=user_id
        ).first()
        if claim_admin is not None and claim_admin.validity_to is not None:
            raise ValidationError(_("core.user.edit_historical_data_error"))
    else:
        claim_admin = claim_admin_class.objects.filter(
            code=data_subset["code"], validity_to__isnull=True
        ).first()

    if claim_admin:
        claim_admin.save_history()
        [setattr(claim_admin, k, v) for k, v in data_subset.items()]
        created = False
    else:
        claim_admin = claim_admin_class(**data_subset)
        created = True

    # TODO update municipalities, regions
    claim_admin.save()
    return claim_admin, created


def create_or_update_core_user(
    user_uuid, username, i_user=None, t_user=None, officer=None, claim_admin=None, silent=False,
    is_superuser=None
):
    """Create or update the core User row that ties the components together.

    It used to take a `user` argument, which callers passed the *acting* user.
    Every branch below overwrote it before it was read, so it never did
    anything - and `user.username = username` a few lines down means that if
    those branches were ever reordered it would have renamed the caller.
    """
    if user_uuid:
        # This intentionally fails if the provided uuid doesn't exist as we don't want clients to set it
        user = User.objects.get(id=user_uuid)
        # There is no history to save for User
        created = False
    elif username:
        user = User.objects.filter(username=username).first()
        created = False
    else:
        user = None
        created = False
    if not user:
        user = User(username=username)
        created = True
    if username:
        user.username = username
    if i_user:
        user.i_user = i_user
    if t_user:
        user.t_user = t_user
    if officer:
        user.officer = officer
    if claim_admin:
        user.claim_admin = claim_admin
    if is_superuser is not None:
        user.is_superuser = is_superuser
    user.save(silent=silent)
    if is_superuser is not None and user.i_user_id:
        # is_superuser feeds InteractiveUser.rights, which is cached per user
        invalidate_user_rights(user.i_user_id)
        cache_delete("cs_InteractiveUserSerializer_" + str(user.i_user_id))
    return user, created


def sign_out_everywhere(logged_user, username_to_sign_out=None):
    """End every outstanding session for a user by moving their revocation point.

    Defaults to the caller's own account. Naming anyone else requires the right
    to update users, the same rule change_user_password applies.
    """
    if username_to_sign_out and username_to_sign_out != logged_user.username:
        if not logged_user.has_perms(CoreConfig.gql_mutation_update_users_perms):
            raise AuthenticationFailed("unauthorized")
        user = User.objects.get(username=username_to_sign_out)
    else:
        user = logged_user

    revocation.revoke(user.pk)


def change_user_password(
    logged_user, username_to_update=None, old_password=None, new_password=None
):
    if username_to_update and username_to_update != logged_user.username:
        if not logged_user.has_perms(CoreConfig.gql_mutation_update_users_perms):
            raise AuthenticationFailed("unauthorized")
        user_to_update = User.objects.get(username=username_to_update)
    else:
        user_to_update = logged_user
        old_password_match = old_password and user_to_update.check_password(
            old_password
        )
        if not (
            old_password_match
            or getattr(user_to_update, "stored_password", None) == CoreConfig.locked_user_password_hash
        ):
            raise ValidationError(_("core.wrong_old_password"))

    user_to_update.set_password(new_password)
    user_to_update.save()


class SelfServicePasswordResetDisabled(PermissionDenied):
    """Self-service password recovery is switched off for this deployment.

    Raised before any account lookup, so the refusal is the same whether the
    account exists or not.
    """

    message = "Self-service password reset is disabled"

    def __init__(self, *args):
        super().__init__(*(args or (self.message,)))


def self_service_password_reset_allowed():
    """Whether `resetPassword` and the token path of `setPassword` are open.

    Read from `CoreConfig.allow_self_service_password_reset` (module
    configuration `allow_self_service_password_reset`, default True). It does
    not affect `change_user_password`: a user changing their own password with
    the old one, or an administrator changing someone else's, still works.
    """
    return bool(CoreConfig.allow_self_service_password_reset)


def _refuse_self_service_reset_if_disabled():
    if not self_service_password_reset_allowed():
        logger.info("Self-service password reset refused: disabled by configuration")
        raise SelfServicePasswordResetDisabled()


def set_user_password(request, username, token, password):
    _refuse_self_service_reset_if_disabled()
    user = User.objects.get(username=username)
    if default_token_generator.check_token(user, token):
        user.set_password(password)
        user.save()
    else:
        raise ValidationError("Invalid Token")


def _clear_jwt_cookies(request):
    if hasattr(request, "COOKIES") and isinstance(request.COOKIES, dict):
        request.COOKIES.pop("JWT", None)
        request.COOKIES.pop("JWT-refresh-token", None)


def _try_auto_provision(username, password):
    user, provisioned = UserManager().auto_provision_user(username=username)
    if provisioned:
        logger.debug(f"User {username} was automatically provisioned")
    if user and user.i_user.check_password(password):
        return user
    return None


@transaction.atomic
def open_admin_session(request, user):
    """Open a Django session for a staff user, for the routed admin site.

    Deliberately not called from `user_authentication`: a session opened at
    password-verification time exists before any second factor has been
    presented. The caller that completes the login flow opens it instead, so the
    ordering is a property of the flow rather than of each call site.
    """
    if not (getattr(user, "is_staff", False) and hasattr(request, "session")):
        return False
    revocation.lock_user(user.pk)
    cutoff = revocation.user_not_before(user.username)
    if cutoff is not None and revocation.token_auth_time(request, user.username, time()) <= cutoff:
        return False
    backend = next(
        (
            b
            for b in settings.AUTHENTICATION_BACKENDS
            if b.endswith("ModelBackend")
        ),
        settings.AUTHENTICATION_BACKENDS[-1],
    )
    login(request, user, backend=backend)
    return True


def user_authentication(request, username, password):
    if not username or not password:
        raise ParseError(_("Missing username or password"))

    _clear_jwt_cookies(request)

    started_at = time()
    user = authenticate(request, username=username, password=password)
    if not user and not User.objects.filter(username__iexact=username).exists():
        user = _try_auto_provision(username, password)

    if not user:
        logger.debug(f"Authentication failed for username: {username}")
        raise AuthenticationFailed("INCORRECT_CREDENTIALS")

    if request is not None:
        request._openimis_password_authentication = (user.username, started_at)
    return user


def check_user_unique_email(user_email):
    if InteractiveUser.objects.filter(
        email=user_email, validity_to__isnull=True
    ).exists():
        return [{"message": "User email %s already exists" % user_email}]
    return []


def reset_user_password(request, username):
    _refuse_self_service_reset_if_disabled()
    user = User.objects.filter(
        Q(username=username) | Q(i_user__email=username),
        *User.filter_validity(),
        *InteractiveUser.filter_validity(prefix="i_user__"),
    ).first()
    # we don't want to inform is a username was not found
    if not user:
        return None

    user.clear_refresh_tokens()

    if not user.email:
        raise ValidationError(
            f"User {username} cannot reset password because he has no email address"
        )

    token = default_token_generator.make_token(user)
    try:
        # Never log the token, nor anything containing it (the reset URL, the
        # rendered message): whoever reads the logs could take over the account.
        logger.info("Sending a password reset email to user %s", user.username)
        params = urlencode({"token": token})
        reset_url = f"{settings.FRONTEND_URL}/set_password?{params}"
        message = loader.render_to_string(
            CoreConfig.password_reset_template,
            {
                "reset_url": reset_url,
                "user": user,
            },
        )
        email_to_send = send_mail(
            subject="[OpenIMIS] Reset Password",
            message=message,
            from_email=settings.EMAIL_HOST_USER,
            recipient_list=[user.email],
            fail_silently=False,
        )
        return email_to_send
    except BadHeaderError:
        return ValueError("Invalid header found.")
