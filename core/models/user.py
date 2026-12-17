import logging
import os
import sys
import uuid
from datetime import timedelta, datetime as py_datetime
from cached_property import cached_property
from core.cache_control import (
    get_claim_admin_flag,
    get_officer_flag,
    get_user_rights,
    get_user_uba_rights,
    set_claim_admin_flag,
    set_officer_flag,
    set_user_rights,
    set_user_uba_rights,
)
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
    Group,
)
from django.core.exceptions import ObjectDoesNotExist
from django.db import models, transaction
from django.utils.crypto import salted_hmac
from graphql import GraphQLResolveInfo
import core
from hashlib import sha256
from secrets import token_hex
from django.contrib.auth.password_validation import validate_password
from ..utils import CachedManager
from .base import ExtendableModel, Language, UUIDModel
from .row_security import ParentScope
from .versioned_model import VersionedModel
from .openimis_model import OpenIMISMigrationModel, OpenIMISHistoryMixin  # , OpenIMISModel
from core.utils import to_list_permissions
from rest_framework.exceptions import AuthenticationFailed
from core.access import has_business_access_perms, has_role_perms
# Safe at module level: core.auth.revocation reaches models through
# apps.get_model, so importing it here is not a cycle.
from core.auth import revocation

logger = logging.getLogger(__name__)


class UserManager(BaseUserManager, CachedManager):
    UNIQUE_FIELDS = {"pk", "uuid", "id", "username"}
    CACHED_FK = {"i_user"}

    def _auto_provisioning_user_group(self, user):
        group = Group.objects.filter(name=core.auto_provisioning_user_group).first()
        if group:
            user_group = UserGroup(user=user, group=group)
            user_group.save()
        else:
            logger.error(f"Group {core.auto_provisioning_user_group} was not found")

    def _create_core_user(self, **fields):
        user = User(**fields)
        user.save()
        return user

    def _create_tech_user(self, username, email, password, **extra_fields):
        tech = TechnicalUser(username=username, email=email, **extra_fields)
        tech.set_password(password)
        tech.save()
        return tech

    def _create_interactive_user(self, username, email, password, **extra_fields):
        if extra_fields is None:
            extra_fields = {}
        if "language__code" not in extra_fields:
            extra_fields["language"] = Language.objects.all().order_by("sort_order").first()
        else:
            extra_fields = {"language": Language.objects.filter(code=extra_fields["language__code"]).first()}
            del extra_fields["language__code"]
        iuser = InteractiveUser(login_name=username, email=email, **extra_fields)
        # Django --noinput without DJANGO_SUPERUSER_PASSWORD creates an unusable password.
        if password is not None:
            iuser.set_password(password)
        iuser.save()
        return iuser

    def create_user(self, username, password, email=None, **kwargs):
        # extra_fields.setdefault("is_staff", False)
        # extra_fields["is_superuser"] = False
        iuser = self._create_interactive_user(username, email, password, **kwargs)
        user, success = self.auto_provision_user(username=username, i_user=iuser)
        return user

    def create_superuser(self, username, password=None, email=None, **kwargs):
        if password is None:
            password = os.environ.get("DJANGO_SUPERUSER_PASSWORD")
        kwargs.setdefault("last_name", "Admin")
        kwargs.setdefault("other_names", "Super")
        iuser = self._create_interactive_user(username, email, password, **kwargs)
        user, success = self.auto_provision_user(username=username, i_user=iuser, is_superuser=True)
        return user

    def auto_provision_user(self, **kwargs):
        # only auto-provision django user if registered as interactive user
        username = kwargs.get("username", kwargs.get("login_name", None))
        if not username:
            raise AuthenticationFailed("INCORRECT_CREDENTIALS")
        i_user = InteractiveUser.objects.filter(
            login_name__iexact=username, *InteractiveUser.filter_validity()
        ).first()
        if not i_user:
            raise AuthenticationFailed("INCORRECT_CREDENTIALS")
        kwargs["i_user"] = i_user
        user = self._create_core_user(**kwargs)
        if core.auto_provisioning_user_group:
            self._auto_provisioning_user_group(user)
        return user, True

    def get_or_create(self, **kwargs):
        if "username" in kwargs:
            user = User.objects.filter(username__iexact=kwargs.get("username")).first()
            if user:
                return user, False

        return self.auto_provision_user(**kwargs)

    def get_queryset(self):
        return super().get_queryset().prefetch_related("i_user")


class TechnicalUser(AbstractBaseUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    username = models.CharField(max_length=50, unique=True)
    email = models.EmailField(blank=True, null=True)
    language = "en"
    is_staff = models.BooleanField(default=False)
    is_superuser = models.BooleanField(default=False)
    validity_from = models.DateTimeField(blank=True, null=True, default=py_datetime.now)
    validity_to = models.DateTimeField(blank=True, null=True)
    is_imis_admin = False
    validity_from = models.DateTimeField(blank=True, null=True, default=py_datetime.now)
    validity_to = models.DateTimeField(blank=True, null=True)

    @property
    def id_for_audit(self):
        return -1

    def delete_history(self, **kwargs):
        """Close the technical user.

        `set_user_deleted` calls this on every component of a user.
        AbstractBaseUser has no such method, so deleting a technical user
        raised AttributeError, which the caller turned into a generic
        failure (OP-3194).
        """
        if self.validity_to is None:
            now = py_datetime.now()
            if self.validity_from is None:
                self.validity_from = now
            self.validity_to = now
            self.save()

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ["password"]

    def _bind_User(self):
        save_required = False
        try:
            usr = User.objects.get(t_user=self)
        except ObjectDoesNotExist:
            usr = User(username=self.username)
            usr.t_user = self
            save_required = True
        if usr.username != self.username:
            usr.username = self.username
            save_required = True
        if save_required:
            usr.shallow_save()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if (
            not self._state.adding
            and self._password is not None
            and (update_fields is None or "password" in update_fields)
        ):
            with transaction.atomic():
                super().save(*args, **kwargs)
                self._bind_User()
                revocation.revoke_for_credential(self, "t_user_id")
            return
        super().save(*args, **kwargs)
        self._bind_User()

    class Meta:
        managed = True
        db_table = "core_TechnicalUser"


class Role(VersionedModel):
    # Legacy tblRole.IsSystem value for IMIS Administrator. IsSystem labels a
    # role for the fixtures and the role-browsing filters; it confers no right
    # and no access decision may be taken on it.
    IMIS_ADMINISTRATOR = 64

    id = models.AutoField(db_column="RoleID", primary_key=True)
    uuid = models.CharField(
        db_column="RoleUUID", max_length=36, default=uuid.uuid4, unique=True
    )
    name = models.CharField(db_column="RoleName", max_length=50)
    alt_language = models.CharField(
        db_column='AltLanguage', max_length=50, blank=True, null=True)
    is_system = models.IntegerField(db_column='IsSystem')
    is_blocked = models.BooleanField(db_column='IsBlocked')
    audit_user_id = models.IntegerField(
        db_column='AuditUserID', blank=True, null=True)

    def natural_key(self):
        return (self.uuid,)

    @classmethod
    def get_queryset(cls, queryset, user, **rows):
        if isinstance(user, GraphQLResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return cls.no_rows(queryset)
        return super().get_queryset(queryset, user, **rows)

    class Meta:
        managed = True
        app_label = 'core'
        db_table = "tblRole"


class RoleRight(VersionedModel):
    id = models.AutoField(db_column="RoleRightID", primary_key=True)
    role = models.ForeignKey(
        Role, models.DO_NOTHING, db_column="RoleID", related_name="rights"
    )
    right_id = models.IntegerField(db_column="RightID")
    uba = models.BooleanField(
        db_column="UBA",
        default=False,
        help_text="False: the right is in the global bag, it is granted everywhere. "
                  "True: the right is granted only on the instances the user has a "
                  "UserBusinessAccess link on, it never appears in the global bag.",
    )
    audit_user_id = models.IntegerField(db_column="AuditUserId", blank=True, null=True)

    @classmethod
    def get_queryset(cls, queryset, user, **rows):
        if isinstance(user, GraphQLResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return cls.no_rows(queryset)
        return super().get_queryset(queryset, user, **rows)

    @classmethod
    def _get_by_uuid(cls, uuid_value):
        """Custom method to look up Role by UUID, which will be used when importing the fixture."""
        try:
            return Role.objects.get(*Role.filter_validity(), uuid=uuid_value)
        except ObjectDoesNotExist:
            raise ValueError(f"Role with UUID {uuid_value} does not exist")

    class Meta:
        managed = True
        app_label = 'core'
        db_table = "tblRoleRight"
        # a role carries a right at most once per bag; the history rows (validity_to
        # set) are not concerned
        constraints = [
            models.UniqueConstraint(
                fields=["role", "right_id", "uba"],
                condition=models.Q(validity_to__isnull=True),
                name="rolerigh_unique_valid_role_right_uba",
            )
        ]


class InteractiveUser(OpenIMISMigrationModel):
    UNIQUE_FIELDS = {"pk", "uuid", "id", "login_name"}
    USE_CACHE = not getattr(settings, "IS_TESTING", False)
    # id = models.AutoField(db_column="UserID", primary_key=True)
    # uuid = models.CharField(
    #     db_column="UserUUID", max_length=36, default=uuid.uuid4, unique=True
    # )
    language = models.ForeignKey(Language, models.DO_NOTHING, db_column="LanguageID")
    last_name = models.CharField(db_column="LastName", max_length=100)
    other_names = models.CharField(db_column="OtherNames", max_length=100)
    phone = models.CharField(db_column="Phone", max_length=50, blank=True, null=True)
    login_name = models.CharField(db_column="LoginName", max_length=50)
    last_login = models.DateTimeField(db_column="LastLogin", null=True, blank=True)
    health_facility_id = models.IntegerField(db_column="HFID", blank=True, null=True)

    # dummy_pwd is always blank. It is actually a transient field used in the Legacy to pass the clear text password in
    # a User object from the ASPX to the DAL where it is processed into/against password and private key/salt)
    # dummy_pwd = models.CharField(db_column='DummyPwd', max_length=25, blank=True, null=True)
    email = models.CharField(db_column="EmailId", max_length=200, blank=True, null=True)
    private_key = models.CharField(
        db_column="PrivateKey",
        max_length=256,
        blank=True,
        null=True,
        help_text="The private key is actually a password salt",
    )
    password = models.CharField(
        db_column="StoredPassword",
        max_length=256,
        blank=True,
        null=True,
        help_text="By default a SHA256 of the private key (salt) and password",
    )

    password_validity = models.DateTimeField(
        db_column="PasswordValidity", blank=True, null=True
    )
    is_associated = models.BooleanField(
        db_column="IsAssociated",
        blank=True,
        null=True,
        help_text="has a claim admin or enrolment officer account",
    )
    # deprecated
    role_id = models.IntegerField(db_column="RoleID", null=True, blank=True)

    @property
    def id_for_audit(self):
        return id

    @property
    def username(self):
        return self.login_name

    def get_username(self):
        return self.login_name

    @property
    def stored_password(self):
        return self.password

    @property
    def user(self):
        return self.user_set.first()

    @stored_password.setter
    def stored_password(self, value):
        logger.warn(
            "You should not use this property to set a password. Use 'password' instead."
        )
        self.password = value

    @property
    def is_staff(self):
        return self.is_superuser

    @property
    def is_superuser(self):
        # The stored flag is the only thing that makes a superuser. It used to
        # fall back on `is_imis_admin`, which resolved the legacy IsSystem=64
        # role: holding that role silently granted every right, bypassing the
        # declared-rights layer entirely.
        # bind once: `user` is a query, and this used to run it twice per call
        user = self.user
        return bool(user and user.is_superuser)

    @is_superuser.setter
    def is_superuser(self, value):
        # likewise, and here it was also a correctness bug: each `self.user`
        # returned a *different* instance, so the flag was set on one object
        # and a second, unmodified one was saved
        user = self.user
        if user:
            user.is_superuser = value
            user.save()
        else:
            raise AttributeError("Cannot set is_superuser: no associated User found")

    def _role_right_ids(self, uba):
        """Right ids carried by the valid roles of this user, in one bag."""
        return sorted({
            int(right_id)
            for right_id in RoleRight.filter_queryset()
            .filter(
                uba=uba,
                role_id__in=[
                    r.role_id
                    for r in UserRole.filter_queryset().filter(user_id=self.id)
                ],
            )
            .values_list("right_id", flat=True)
        })

    @property
    def rights(self):
        """
        The global bag: rights granted everywhere. The rights a role carries with
        `RoleRight.uba = True` are deliberately not part of it, see `uba_rights`.
        """
        rights = get_user_rights(self.id)
        if rights:
            return rights
        if self.is_superuser:
            rights = to_list_permissions()
        else:
            rights = self._role_right_ids(uba=False)
        set_user_rights(self.id, rights)
        return rights

    @property
    def uba_rights(self):
        """
        The UBA bag: rights the user does not hold globally, granted solely on the
        business objects reached through a valid UserBusinessAccess link. Disjoint
        from `rights` for any right the roles do not also grant globally.
        """
        rights = get_user_uba_rights(self.id)
        if rights is not None:
            return rights
        rights = [] if self.is_superuser else self._role_right_ids(uba=True)
        set_user_uba_rights(self.id, rights)
        return rights

    @property
    def rights_str(self):
        rights = [str(r) for r in self.rights]
        return rights

    @cached_property
    def health_facility(self):
        if self.health_facility_id:
            hf_model = apps.get_model("location", "HealthFacility")
            if hf_model:
                return hf_model.objects.filter(pk=self.health_facility_id).first()
        return None

    @property
    def is_officer(self):
        is_officer = get_officer_flag(self.login_name)
        if is_officer is None:
            is_officer = Officer.objects.filter(
                code=self.login_name, has_login=True, *Officer.filter_validity()
            ).exists()
            set_officer_flag(self.login_name, is_officer)
        return is_officer

    @property
    def is_claim_admin(self):
        # Unlike Officer ClaimAdmin model was moved to the claim module,
        # and it's not granted that the module is installed.
        if "claim" in sys.modules:
            is_claim_admin = get_claim_admin_flag(self.login_name)
            if is_claim_admin is None:

                from core.models.user import ClaimAdmin

                is_claim_admin = ClaimAdmin.objects.filter(
                    code=self.login_name, has_login=True, *ClaimAdmin.filter_validity()
                ).exists()
                set_claim_admin_flag(self.login_name, is_claim_admin)
            return is_claim_admin
        else:
            return False

    @property
    def is_imis_admin(self):
        """
        Deprecated: Use is_superuser instead. This will be removed in a future version.

        It used to answer "does this user hold the role whose IsSystem is 64?".
        `IsSystem` is a legacy bitmask that labels a role, and labelling a role
        is not granting a right: the rights a role carries are the ones
        declared for it. The property now reports the stored superuser flag and
        nothing else, so no access decision depends on IsSystem any more.
        """
        return self.is_superuser

    @classmethod
    def locked_from_database(cls, pk):
        """Read and lock the current database row, bypassing the object cache."""
        return cls.objects.all().select_for_update().get(pk=pk)

    def set_password(self, raw_password, private_key=None):
        validate_password(raw_password)
        self.private_key = private_key or token_hex(128)
        pwd_hash = sha256()
        pwd_hash.update(f"{raw_password.rstrip()}{self.private_key}".encode())
        self.password = (
            pwd_hash.hexdigest().upper()
        )  # Legacy requires this to be uppercase

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if (
            not self._state.adding
            and (update_fields is None or "password" in update_fields)
            and "password" in self.get_dirty_fields()
        ):
            with transaction.atomic():
                result = super().save(*args, **kwargs)
                revocation.revoke_for_credential(self, "i_user_id")
            return result
        return super().save(*args, **kwargs)

    def check_password(self, raw_password):
        from hashlib import sha256

        pwd_hash = sha256()
        pwd_hash.update(f"{raw_password.rstrip()}{self.private_key}".encode())
        pwd_hash = pwd_hash.hexdigest()
        # logger.debug("pwd_hash %s -> %s, stored: %s",
        # f"{raw_password.rstrip()}{self.private_key}", pwd_hash, self.password)
        # hashlib gives a lowercase digest while the legacy gives an uppercase one
        return pwd_hash == self.password.lower()

    @classmethod
    def is_interactive_user(cls, user):
        if isinstance(user, InteractiveUser):
            return user
        elif isinstance(user, User) and user.i_user is not None:
            return user.i_user
        else:
            return None

    @classmethod
    def get_email_field_name(cls):
        return "email"

    @classmethod
    def get_queryset(cls, queryset, user, *, validity=None, audits=None):
        """The interactive users `user` may read (OP-3124 / OP-3320).

        Users holding the users query right see every interactive user; anyone else
        only their own record, so `node(id)` cannot be enumerated for other users'
        PII. `user` is the request user (core User), never its i_user: an
        InteractiveUser has no `is_anonymous`, which made this crash.
        """
        if isinstance(user, GraphQLResolveInfo):
            user = user.context.user
        if queryset is None:
            queryset = cls.objects.all()
        if user is None or getattr(user, "is_anonymous", True):
            if settings.ROW_SECURITY:
                queryset = queryset.filter(id=-1)
        else:
            from core.apps import CoreConfig
            if not user.has_perms(CoreConfig.gql_query_users_perms):
                own_id = getattr(user, "i_user_id", None)
                queryset = queryset.filter(id=own_id) if own_id else queryset.filter(id=-1)
        # Validity / audits (OP-2029) are applied by RowSecurityMixin.
        return super().get_queryset(queryset, user, validity=validity, audits=audits)

    class Meta:
        managed = True
        app_label = 'core'
        db_table = "tblUsers"


class Officer(VersionedModel, ExtendableModel):
    id = models.AutoField(db_column="OfficerID", primary_key=True)
    uuid = models.CharField(
        db_column="OfficerUUID", max_length=36, default=uuid.uuid4, unique=True
    )
    code = models.CharField(db_column="Code", max_length=50)
    last_name = models.CharField(db_column="LastName", max_length=100)
    other_names = models.CharField(db_column="OtherNames", max_length=100)
    dob = models.DateField(db_column="DOB", blank=True, null=True)
    phone = models.CharField(db_column="Phone", max_length=50, blank=True, null=True)
    location = models.ForeignKey(
        "location.Location",
        models.DO_NOTHING,
        db_column="LocationId",
        blank=True,
        null=True,
    )
    substitution_officer = models.ForeignKey(
        "self", models.DO_NOTHING, db_column="OfficerIDSubst", blank=True, null=True
    )
    works_to = models.DateTimeField(db_column="WorksTo", blank=True, null=True)
    veo_code = models.CharField(
        db_column="VEOCode", max_length=50, blank=True, null=True
    )
    veo_last_name = models.CharField(
        db_column="VEOLastName", max_length=100, blank=True, null=True
    )
    veo_other_names = models.CharField(
        db_column="VEOOtherNames", max_length=100, blank=True, null=True
    )
    veo_dob = models.DateField(db_column="VEODOB", blank=True, null=True)
    veo_phone = models.CharField(
        db_column="VEOPhone", max_length=25, blank=True, null=True
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID")
    # rowid = models.TextField(db_column='RowID', blank=True, null=True)   This field type is a guess.
    email = models.CharField(db_column="EmailId", max_length=200, blank=True, null=True)
    phone_communication = models.BooleanField(
        db_column="PhoneCommunication", blank=True, null=True
    )
    address = models.CharField(
        db_column="permanentaddress", max_length=100, blank=True, null=True
    )
    has_login = models.BooleanField(db_column="HasLogin", blank=True, null=True)

    # user = models.ForeignKey(User, db_column='UserID', blank=True, null=True, on_delete=models.CASCADE)

    def name(self):
        return " ".join(n for n in [self.last_name, self.other_names] if n is not None)

    def __str__(self):
        return "[%s] %s" % (self.code, self.name())

    @property
    def id_for_audit(self):
        return id

    @property
    def username(self):
        return self.code

    def get_username(self):
        return self.code

    @property
    def is_staff(self):
        return False

    @property
    def is_superuser(self):
        return False

    @cached_property
    def rights(self):
        return []

    @cached_property
    def rights_str(self):
        return []

    def set_password(self, raw_password):
        raise NotImplementedError("Shouldn't set a password on an Officer")

    def check_password(self, raw_password):
        return False

    @property
    def officer_allowed_locations(self):
        """Every location this officer may see: their villages, and the ancestors of those.

        Each level is read straight off the officer-village rows by following
        `parent` one more hop, so the database resolves the whole hierarchy in
        one statement. `distinct()` collapses each level inside its subquery -
        villages in a ward share a parent, so a few hundred villages are a few
        dozen wards and a handful of districts - which keeps every `IN` a
        subquery over the officer's own rows rather than a list of ids.

        It used to walk `parent` in Python: one query per village plus one per
        hop, neither relation being select_related, then the collected uuids
        sent back as a literal list (OP-3197).
        """
        from location.apps import LocationConfig
        from location.models import Location, OfficerVillage

        villages = OfficerVillage.objects.filter(
            officer=self, validity_to__isnull=True
        )

        condition = models.Q(id__in=villages.values("location_id").distinct())
        hops = "location"
        for _ in range(len(LocationConfig.location_types) - 1):
            hops += "__parent"
            condition |= models.Q(id__in=villages.values(f"{hops}_id").distinct())

        return Location.objects.filter(condition)

    @classmethod
    def get_queryset(cls, queryset, user, **rows):
        if isinstance(user, GraphQLResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return cls.no_rows(queryset)
        if rows.get("validity") is None and rows.get("audits") is None:
            # live officers unless validity / audits are asked for: OfficerGQLType
            # used to filter them for every officer connection (OP-3317)
            queryset = cls.filter_queryset(queryset)
        return super().get_queryset(queryset, user, **rows)

    class Meta:
        managed = True
        app_label = 'core'
        db_table = "tblOfficer"


class ClaimAdmin(VersionedModel):
    id = models.AutoField(db_column="ClaimAdminId", primary_key=True)
    uuid = models.CharField(
        db_column="ClaimAdminUUID", max_length=36, default=uuid.uuid4, unique=True
    )

    code = models.CharField(
        db_column="ClaimAdminCode", max_length=50, blank=True, null=True
    )
    last_name = models.CharField(
        db_column="LastName", max_length=100, blank=True, null=True
    )
    other_names = models.CharField(
        db_column="OtherNames", max_length=100, blank=True, null=True
    )
    dob = models.DateField(db_column="DOB", blank=True, null=True)
    email_id = models.CharField(
        db_column="EmailId", max_length=200, blank=True, null=True
    )
    phone = models.CharField(db_column="Phone", max_length=50, blank=True, null=True)
    health_facility = models.ForeignKey(
        "location.HealthFacility",
        models.DO_NOTHING,
        db_column="HFId",
        blank=True,
        null=True,
    )
    has_login = models.BooleanField(db_column="HasLogin", blank=True, null=True)

    audit_user_id = models.IntegerField(db_column="AuditUserId", blank=True, null=True)
    # row_id = models.BinaryField(db_column='RowId', blank=True, null=True)

    def __str__(self):
        return self.code + " " + self.last_name + " " + self.other_names

    # As visible as the health facility the administrator works for. HealthFacility
    # scopes itself in code, so this restricts through its queryset. An
    # administrator with no health facility stays visible, as a null location does
    # in the location filter this replaces.
    row_scope = ParentScope("health_facility", allow_null=True)

    @classmethod
    def get_queryset(cls, queryset, user=None, *, validity=None, audits=None):
        # Hides deleted rows unless asked; None stays "all rows" for REST callers.
        queryset = cls.apply_row_filters(queryset, validity, audits, default=cls.filter_queryset)
        return super().get_queryset(queryset, user)

    @property
    def id_for_audit(self):
        return self.audit_user_id

    @property
    def username(self):
        return self.code

    def get_username(self):
        return self.code

    @property
    def is_staff(self):
        return False

    @property
    def is_superuser(self):
        return False

    def set_password(self, raw_password):
        raise NotImplementedError("Shouldn't set a password on an Officer")

    def check_password(self, raw_password):
        return False

    @property
    def officer_allowed_locations(self):
        """Every location this claim administrator may see.

        That is the district their health facility sits in, its parent, and
        everything beneath it. The descendants used to be collected one level
        at a time in Python and sent back as a literal uuid list, which grows
        with the number of villages in the district; they are a bounded set of
        `parent` hops instead (OP-3197).

        A district with no parent no longer raises - the old first line read
        `district.parent.uuid` unguarded.
        """
        from location.apps import LocationConfig

        Location = apps.get_model('location', 'Location')
        district_id = self.health_facility.location_id

        condition = models.Q(id=district_id) | models.Q(
            id__in=Location.objects.filter(id=district_id).values("parent_id")
        )
        hops = "parent"
        for _ in range(len(LocationConfig.location_types) - 1):
            condition |= models.Q(**{f"{hops}_id": district_id})
            hops += "__parent"

        return Location.objects.filter(condition)

    class Meta:
        managed = True
        app_label = 'core'
        db_table = "tblClaimAdmin"


class UserRole(VersionedModel):
    id = models.AutoField(db_column="UserRoleID", primary_key=True)
    user = models.ForeignKey(
        InteractiveUser,
        models.DO_NOTHING,
        db_column="UserID",
        related_name="user_roles",
    )
    role = models.ForeignKey(
        Role, models.DO_NOTHING, db_column="RoleID", related_name="user_roles"
    )
    audit_user_id = models.IntegerField(db_column="AudituserID", blank=True, null=True)

    class Meta:
        managed = True
        app_label = 'core'
        db_table = "tblUserRole"


class User(UUIDModel, OpenIMISHistoryMixin, PermissionsMixin):

    # update_cache() reads UNIQUE_FIELDS off the *instance* to write the alias
    # entries that let a lookup by username resolve to the cached object. It
    # lives on UserManager too, but that copy is invisible from here, so without
    # this the username alias was never written and every authentication missed
    # the cache. InteractiveUser declares its own for the same reason.
    UNIQUE_FIELDS = {"pk", "uuid", "id", "username"}
    USE_CACHE = not getattr(settings, "IS_TESTING", False)
    username = models.CharField(unique=True, max_length=50)
    t_user = models.ForeignKey(
        TechnicalUser, on_delete=models.CASCADE, blank=True, null=True
    )
    i_user = models.ForeignKey(
        InteractiveUser, on_delete=models.CASCADE, blank=True, null=True
    )
    officer = models.ForeignKey(
        Officer, on_delete=models.CASCADE, blank=True, null=True
    )
    claim_admin = models.ForeignKey(
        ClaimAdmin, on_delete=models.CASCADE, blank=True, null=True
    )

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = []

    objects = UserManager()

    @staticmethod
    def filter_validity(arg="validity", prefix="", **kwargs):
        return []

    def get_username(self):
        return self.username

    def check_password(self, *args, **kwargs):
        credential = self._u
        if credential is None:
            return False
        if isinstance(credential, InteractiveUser) and not credential._state.adding:
            # Password authentication must see a rotation made by another
            # worker even when the wrapper still has a cached interactive user.
            credential = InteractiveUser.objects.all().filter(pk=credential.pk).first()
            if credential is None:
                return False
            self.i_user = credential
        return credential.check_password(*args, **kwargs)

    def save_history(self, **kwargs):
        # Prevent from saving history. It would lead to error due to username uniqueness.
        pass

    def delete_history(self, **kwargs):
        """Nothing to mark here - core_User carries no deletion marker.

        The table has neither `active` nor `ValidityTo`, which is why
        `filter_validity` above returns no clause: whether a user is deleted
        is answered by its components, and `resolve_users` filters on
        `i_user`. Deleting those is what `set_user_deleted` is for.

        This override exists to stop the mixin's real `delete_history` from
        bumping `version` on a row where that means nothing. If a marker on
        core_User is ever wanted, it is a schema change, not this method.
        """
        pass

    @property
    def _u(self):
        return self.i_user or self.officer or self.claim_admin or self.t_user

    @property
    def language(self):
        return self._u.langage if self._u else None

    """
    Check if the user has the specified permissions, with optional business-level access control.

    This method first evaluates standard Django permissions based on the user's superuser status
    and the provided permission list. If standard permissions are insufficient and business-level
    permissions are provided, it checks for specific business object access through the
    UserBusinessAccess model.

    Args:
        perm_list (list): A list of permission strings to check against the user's rights.
            If empty, the method will return True (no permissions required).
        access_requirements (list, optional): Business access fallback (the "business
            map", see ``core.access.ACCESS_REQUIREMENT_FORMAT``), one map or a list:
            ``['app_label.modelname', object_ref]`` or
            ``['app_label.modelname' or None, object_ref, link_type or [link_types]]``,
            object_ref being the primary key or uuid of the object. When the global bag
            fails, a right is still granted if it is in the user's UBA bag
            (``RoleRight.uba = True``) and the user holds a valid UserBusinessAccess
            link on one of the objects, under one of the demanded link types.
            Deprecated: ``['app_label.modelname', object_id, [perm_ids...]]``, where
            those rights held globally plus any link on the object grant access.
        list_evaluation_or (bool, optional): Determines how permissions in perm_list are evaluated.
            - If True: User must have at least one permission from perm_list (OR logic).
            - If False: User must have all permissions from perm_list (AND logic).
            Defaults to True.

    Returns:
        bool: True if the user has the required permissions, False otherwise.

    Notes:
        - Superusers always have access (returns True).
        - If perm_list is empty or None, returns True.
        - Business access checking only occurs if standard permissions fail
          and access_requirements is provided.
        - The method uses UserBusinessAccess to verify time-bound access to specific
          business objects (``core.access.has_business_access_perms``).
    """
    def has_perms(self, perm_list, obj=None, access_requirements=None, list_evaluation_or=True):
        if not perm_list and not access_requirements:
            return True
        if isinstance(perm_list, str):
            perm_list = [perm_list]
        has_perm = bool(perm_list) and has_role_perms(
            self, perm_list, list_evaluation_or=list_evaluation_or
        )
        # once we use django user super().has_perm(perm_list, obj)
        if not has_perm and access_requirements:
            has_perm = has_business_access_perms(
                self,
                perm_list,
                access_requirements,
                list_evaluation_or=list_evaluation_or,
            )

        return has_perm

    @property
    def id_for_audit(self):
        return self.i_user_id or -1

    @property
    def last_login(self):
        return getattr(self._u, "last_login")

    @last_login.setter
    def last_login(self, value):
        return setattr(self._u, "last_login", value)

    @property
    def is_anonymous(self):
        return False

    @property
    def is_authenticated(self):
        return True

    @property
    def is_staff(self):
        return self._u.is_staff

    @property
    def is_imis_admin(self):
        """Deprecated: use `is_superuser`. Kept while callers migrate."""
        if self.is_superuser:
            return True
        user = self._u
        if user and isinstance(user, InteractiveUser):
            return user.is_imis_admin
        else:
            return False

    @property
    def is_active(self):
        if self.i_user:
            return self.i_user.active
        else:
            if self._u.validity_from is None and self._u.validity_to is None:
                return True
            now = py_datetime.now()
            if self._u.validity_from is not None and self._u.validity_from > now:
                return False
            if self._u.validity_to is not None and self._u.validity_to < now:
                return False
            return True

    def has_perm(self, perm, obj=None):
        i_user = self.i_user if obj is None else obj.i_user
        if i_user is not None:
            if i_user.is_superuser:
                return True
            wanted = {str(perm)}
            if not str(perm).isdigit():
                from core.rights_sync import right_id_for_permission_name

                right_id = right_id_for_permission_name(str(perm))
                if right_id is not None:
                    wanted.add(str(right_id))
            if any(str(right) in wanted for right in i_user.rights):
                return True
        return super(User, self).has_perm(perm, obj)

    @property
    def rights(self):
        if self.i_user:
            return self.i_user.rights
        return []

    def set_password(self, raw_password):
        if self._u and hasattr(self._u, "set_password"):
            return self._u.set_password(raw_password)
        self.clear_refresh_tokens()
        return None

    def clear_refresh_tokens(self):
        for refresh in self.refresh_tokens.filter(revoked__isnull=True):
            refresh.revoke()

    def get_session_auth_hash(self):
        """An HMAC over the credentials whose change has to end the session.

        `get_user` compares this on every session-authenticated request and
        flushes on a mismatch, so it is the only point where a revocation reaches
        the session arm. It used to hash the username, which never changes -
        hence neither a password change nor `sign_out_everywhere` ever ended a
        session. A role change moves nothing here, which is deliberate.
        """
        return self._get_session_auth_hash()

    def get_session_auth_fallback_hash(self):
        # `get_user` calls this on every mismatch, a state only reachable since
        # the hash above started tracking credentials.
        for fallback_secret in settings.SECRET_KEY_FALLBACKS:
            yield self._get_session_auth_hash(secret=fallback_secret)

    def _get_session_auth_hash(self, secret=None):
        key_salt = "core.User.get_session_auth_hash"
        # `password` is the stored hash on both user models that can be staff;
        # the not-before adds the revocations that leave it alone. Both are read
        # past the object cache: a worker's older copy would hash differently,
        # flushing a valid session there or keeping a revoked one.
        stored_password = self._stored_password()
        not_before = revocation.user_not_before(self.username)
        # Length-prefixed: either component can contain any separator, and a
        # plain join would let two different triples share one hash.
        parts = (
            self.username,
            stored_password,
            "" if not_before is None else str(not_before),
        )
        payload = "".join(f"{len(part)}:{part}" for part in parts)
        # sha256 as Django pins for this same hash; salted_hmac defaults to sha1.
        return salted_hmac(
            key_salt, payload, secret=secret, algorithm="sha256"
        ).hexdigest()

    def _stored_password(self):
        _u = self._u
        if _u is None or _u.pk is None or getattr(_u, "password", None) is None:
            return ""
        # .all() first: a plain QuerySet, which the object cache does not answer.
        return (
            type(_u).objects.all().filter(pk=_u.pk).values_list("password", flat=True).first()
            or ""
        )

    def get_health_facility(self):
        if self.claim_admin:
            return self.claim_admin.health_facility
        if self.i_user:
            return self.i_user.health_facility
        return None

    @property
    def health_facility(self):
        return self.get_health_facility()

    def __getattr__(self, name):
        if name == "_u":
            raise ValueError("wrapper has not been initialised")
        elif name == "__name__":
            return self.username
        elif name.startswith("_"):
            # Never proxy private or protocol lookups: graphql-core 3 probes __await__
            # on every resolved value, and Django's refresh_from_db looks up
            # _prefetched_objects_cache. On a row with deferred fields, reaching _u
            # reloads the row, which looks the attribute up again, until the
            # recursion limit.
            raise AttributeError(f"User has no attribute {name}")
        elif hasattr(self._u, name):
            return getattr(self._u, name)
        elif name in self.__dict__:
            return self.__dict__[name]
        else:
            raise AttributeError(f"User has no attribute {name}")

    def __call__(self, *args, **kwargs):
        # if not self._u:
        #     raise ValueError('wrapper has not been initialised')
        if len(args) == 0 and len(kwargs) == 0 and not callable(self._u):
            # This happens when doing callable(user). Since this is a method, the class looks callable but it is not
            # To avoid this, we'll just return the object when calling it. This avoid issues in Django templates
            return self
        return self._u(*args, **kwargs)

    def __str__(self):
        if self.i_user:
            utype = "i"
        elif self.t_user:
            utype = "t"
        elif self.officer:
            utype = "o"
        elif self.claim_admin:
            utype = "c"
        else:
            utype = "?"
        return "(%s) %s [%s]" % (utype, self.username, self.id)

    def save(self, *args, **kwargs):
        # User is a wrapper: most of what it is asked to save - a new password,
        # for instance - is stored on the sub-objects and leaves the User row
        # itself untouched. Track the sub-objects that were actually written so
        # that such a composite save is not reported as a failure by the
        # "no changes in fields" guard of the base model.
        sub_object_saved = False
        if self.i_user:
            try:
                self.i_user.save()
                sub_object_saved = True
            except Exception as e:
                logger.debug(f"cannot save i_user: {e}")
        if self.officer:
            try:
                self.officer.save()
                sub_object_saved = True
            except Exception as e:
                logger.debug(f"cannot save officer {e}")
        if self.claim_admin:
            try:
                self.claim_admin.save()
                sub_object_saved = True
            except Exception as e:
                logger.debug(f"cannot save claim_admin {e}")
        if self.t_user:
            try:
                self.t_user.save()
                sub_object_saved = True
            except Exception as e:
                logger.debug(f"cannot save t_user {e}")
        if sub_object_saved:
            if not self.is_dirty(check_relationship=True):
                # The sub-objects carried the whole change, the User row has
                # nothing to write: no update to attempt, hence nothing to fail.
                return None
            # The User row is written too, but a sub-object was already updated:
            # the composite save is a success whatever this row has left to do.
            kwargs["silent"] = True
        # No sub-object was updated: the usual "no changes in fields" guard
        # applies, a save that changes strictly nothing is still an error.
        return super().save(*args, **kwargs)

    def shallow_save(self, *args, **kwargs):
        """Unlike save(), shallow_save() won't attempt to save the subobjects, useful to avoid infinite recursion"""
        super().save(*args, **kwargs)

    @classmethod
    def get_queryset(cls, queryset, user, **rows):
        if isinstance(user, GraphQLResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return cls.no_rows(queryset)
        return super().get_queryset(queryset, user, **rows)

    class Meta:
        managed = True
        db_table = "core_User"


class TokenRevocation(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True)
    not_before = models.FloatField(null=True)
    revoked_logins = models.JSONField(default=dict)


class SavedRefreshLogin(models.Model):
    token_digest = models.CharField(max_length=64, primary_key=True)
    login_id = models.CharField(max_length=100)
    authenticated_at = models.FloatField()
    expires_at = models.FloatField(db_index=True)


class UserGroup(models.Model):
    user = models.ForeignKey(User, models.DO_NOTHING)
    group = models.ForeignKey(Group, models.DO_NOTHING)

    class Meta:
        managed = False
        db_table = "core_User_groups"
        app_label = 'core'
        unique_together = (("user", "group"),)


def _get_default_expire_date():
    return py_datetime.now() + timedelta(days=1)


def _query_export_path(instance, filename):
    # file will be uploaded to MEDIA_ROOT/user_<id>/<filename>
    return f"query_exports/user_{instance.user.uuid}/{filename}"
