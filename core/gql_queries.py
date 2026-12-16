import graphene
import location.gql_queries
from core import ExtendedConnection
from core.models import (
    Officer,
    Role,
    RoleRight,
    UserRole,
    User,
    InteractiveUser,
    UserMutation,
    Language,
    UserBusinessAccess,
)
from graphene_django import DjangoObjectType
from location.models import HealthFacility, UserDistrict
from core.apps import CoreConfig
from core.auth import devices
from core.user_types import UserTypeEnum, get_user_types
from django.utils.translation import gettext as _
from django.core.exceptions import PermissionDenied
from .gql import MaxLengthConstraintsGQLType, build_max_length_constraints  # noqa: F401  (re-exported)
from .utils import prefix_filterset
from core.gql import ScopedQuerysetMixin


def is_own_user_record(user_record, info):
    """
    True when the User row being resolved is the logged-in user themselves.

    Reading one's own core User row does not require gql_query_users_perms: see
    the self fallback in Query.resolve_users.
    """
    context_user_id = getattr(info.context.user, "id", None)
    return (
        context_user_id is not None
        and getattr(user_record, "id", None) == context_user_id
    )


def is_own_interactive_user(i_user, info):
    """Same as is_own_user_record, for the InteractiveUser behind the logged-in User."""
    context_i_user_id = getattr(info.context.user, "i_user_id", None)
    return (
        context_i_user_id is not None
        and getattr(i_user, "id", None) == context_i_user_id
    )


def check_linked_object_access(is_own_record, info):
    """
    Gate an object linked to a user record: health facility, officer, claim
    admin, roles, districts.

    With gql_query_users_perms, nothing changes. Without it, these are readable
    on your own record only - reading your own profile needs no right, reading
    somebody else's does. What the caller may reach from there is left to the
    module that owns it: location lets a walk go up the tree from any object
    you hold, in location.gql_queries.check_location_walk, and row-secures the
    way down in the querysets of its reverse relations.
    """
    if info.context.user.has_perms(CoreConfig.gql_query_users_perms):
        return
    if not is_own_record:
        raise PermissionDenied(_("unauthorized"))


class OfficerGQLType(ScopedQuerysetMixin, DjangoObjectType):
    """
    This type corresponds to the Enrolment Officer but is a bit more generic than just Enrolment.
    """

    class Meta:
        model = Officer
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "uuid": ["exact"],
            "code": ["exact", "icontains"],
            "last_name": ["exact", "icontains"],
            "other_names": ["exact", "icontains"],
            "dob": ["exact"],
        }
        connection_class = ExtendedConnection


class RoleGQLType(ScopedQuerysetMixin, DjangoObjectType):
    system_role_id = graphene.Int()
    name = graphene.String()

    class Meta:
        model = Role
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "uuid": ["exact"],
            "name": ["exact", "istartswith", "icontains", "iexact"],
            "is_blocked": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_name(self, info):
        return _(self.name)


class UserRoleGQLType(DjangoObjectType):
    class Meta:
        model = UserRole
        filter_fields = {
            "id": ["exact"],
            "user": ["exact"],
            "role": ["exact"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return Role.get_queryset(queryset, info)


class RoleRightGQLType(ScopedQuerysetMixin, DjangoObjectType):
    class Meta:
        model = RoleRight
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "right_id": ["exact"],
            "uba": ["exact"],
            **prefix_filterset("role__", RoleGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection


class InteractiveUserGQLType(DjangoObjectType):
    """
    The InteractiveUser represents the regular openIMIS allowed to connect to the web interface. Enrolment Officers
    and Claim Administrators can exist without having web access but when they do, they have a corresponding
    InteractiveUser, linked by their "code" aka "login_name"
    """

    language_id = graphene.String()
    health_facility = graphene.Field(
        location.gql_queries.HealthFacilityGQLType,
        description="Health Facility is not a foreign key in the database, this field resolves it manually, use only "
        "if necessary.",
    )
    roles = graphene.List(
        RoleGQLType,
        description="Same as userRoles but a straight list, without the M-N relation",
    )
    default_rows_per_page = graphene.Int()
    is_superuser = graphene.Boolean(
        description="True if the user has full access, either through the core User flag "
        "or by holding the IMIS Administrator role. Not a database column, it is derived."
    )

    class Meta:
        model = InteractiveUser
        interfaces = (graphene.relay.Node,)
        exclude = ("stored_password", "password", "private_key")
        filter_fields = {
            "id": ["exact"],
            "uuid": ["exact"],
            "last_name": ["icontains"],
            "other_names": ["icontains"],
            "phone": ["iexact"],
            "login_name": ["iexact"],
            "email": ["iexact"],
            "is_associated": ["exact"],
            "language_id": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_is_superuser(self, info, **kwargs):
        if not info.context.user.has_perms(
            CoreConfig.gql_query_users_perms
        ) and not is_own_interactive_user(self, info):
            raise PermissionDenied(_("unauthorized"))
        return self.is_superuser

    def resolve_health_facility(self, info, **kwargs):
        check_linked_object_access(is_own_interactive_user(self, info), info)
        if self.health_facility_id:
            return (
                HealthFacility.get_queryset(None, info)
                .filter(pk=self.health_facility_id)
                .first()
            )
        else:
            return None

    def resolve_roles(self, info, **kwargs):
        check_linked_object_access(is_own_interactive_user(self, info), info)
        if self.user_roles:
            return Role.objects.filter(validity_to__isnull=True).filter(
                user_roles__user_id=self.id, user_roles__validity_to__isnull=True
            )
        else:
            return None

    def resolve_user_roles(self, info, **kwargs):
        # Same data as `roles`, exposed through the user_roles reverse relation;
        # gate it the same way so it can't be used to bypass resolve_roles.
        check_linked_object_access(is_own_interactive_user(self, info), info)
        return self.user_roles

    def resolve_role_id(self, info, **kwargs):
        # Legacy role_id column is auto-exposed as roleId — a role assignment;
        # gate it like the other role fields.
        if not info.context.user.has_perms(
            CoreConfig.gql_query_users_perms
        ) and not is_own_interactive_user(self, info):
            raise PermissionDenied(_("unauthorized"))
        return self.role_id

    def resolve_userdistrict_set(self, info, **kwargs):
        check_linked_object_access(is_own_interactive_user(self, info), info)
        if self.userdistrict_set:
            return self.userdistrict_set.filter(*UserDistrict.filter_validity())
        else:
            return None

    def resolve_default_rows_per_page(self, info, **kwargs):
        if not isinstance(self.json_ext, dict):
            return None
        value = self.json_ext.get("default_rows_per_page")
        return value

    @classmethod
    def get_queryset(cls, queryset, info):
        return InteractiveUser.get_queryset(queryset, info)


class UserGQLType(ScopedQuerysetMixin, DjangoObjectType):
    """
    This type provides an abstraction of the various user types, TechnicalUser and InteractiveUser. It corresponds
    to the core_User table added in the modular version. The TechnicalUser is for now not exposed here as it is not
    managed through this API.
    """

    client_mutation_id = graphene.String()
    rights = graphene.List(graphene.String)
    health_facility = graphene.Field(location.gql_queries.HealthFacilityGQLType)
    other_names = graphene.String()
    last_name = graphene.String()
    email = graphene.String()
    phone = graphene.String()
    user_types = graphene.List(UserTypeEnum)
    has_second_factor = graphene.Boolean(
        description="Whether the user has a confirmed second-factor device"
    )
    # is_superuser = graphene.Boolean()

    class Meta:
        model = User
        filter_fields = {
            "id": ["exact"],
            "username": ["exact", "icontains"],
            **prefix_filterset("i_user__", InteractiveUserGQLType._meta.filter_fields),
            **prefix_filterset("officer__", OfficerGQLType._meta.filter_fields),
        }
        interfaces = (graphene.relay.Node,)
        connection_class = ExtendedConnection

    # healthFacility, officer and claimAdmin hang off the User row with no right
    # of their own, so without these guards the self fallback of resolve_users
    # would hand an entry point into the location module to any logged-in user.
    def resolve_health_facility(self, info):
        check_linked_object_access(is_own_user_record(self, info), info)
        return self.health_facility

    def resolve_officer(self, info):
        check_linked_object_access(is_own_user_record(self, info), info)
        return self.officer

    def resolve_claim_admin(self, info):
        check_linked_object_access(is_own_user_record(self, info), info)
        return self.claim_admin

    def resolve_client_mutation_id(self, info):
        if not info.context.user.has_perms(
            CoreConfig.gql_query_users_perms
        ) and not is_own_user_record(self, info):
            raise PermissionDenied(_("unauthorized"))
        user_mutation = (
            self.mutations.select_related("mutation").filter(mutation__status=0).first()
        )
        return user_mutation.mutation.client_mutation_id if user_mutation else None

    def resolve_user_types(self, info, **kwargs):
        if not info.context.user.has_perms(
            CoreConfig.gql_query_users_perms
        ) and not is_own_user_record(self, info):
            raise PermissionDenied(_("unauthorized"))
        return get_user_types(self)

    def resolve_has_second_factor(self, info, **kwargs):
        caller = info.context.user
        if getattr(caller, "id", None) != self.id and not caller.has_perms(
            CoreConfig.gql_query_users_perms
        ):
            raise PermissionDenied(_("unauthorized"))
        return devices.has_second_factor(self)


class PermissionOpenImisGQLType(graphene.ObjectType):
    perms_name = graphene.String()
    perms_value = graphene.Int()


class ModulePermissionGQLType(graphene.ObjectType):
    module_name = graphene.String()
    permissions = graphene.List(PermissionOpenImisGQLType)


class ModulePermissionsListGQLType(graphene.ObjectType):
    module_perms_list = graphene.List(ModulePermissionGQLType)


class CustomFilterOptionGQLType(graphene.ObjectType):
    field = graphene.String()
    filter = graphene.List(graphene.String)
    type = graphene.String()


class CustomFilterGQLType(graphene.ObjectType):
    object_class_name = graphene.String()
    code = graphene.String()
    type = graphene.String()
    possible_filters = graphene.List(CustomFilterOptionGQLType)


class UserMutationGQLType(ScopedQuerysetMixin, DjangoObjectType):
    """
    This intermediate object links Mutations to Users. Beware of the confusion between the user performing the mutation
    and the users affected by that mutation, the latter being listed in this object.
    """

    class Meta:
        model = UserMutation


class LanguageGQLType(DjangoObjectType):
    class Meta:
        model = Language
        filter_fields = {
            "language_code": ["exact"],
            "name": ["exact"],
            "sort_order": ["exact"],
        }

    @classmethod
    def get_queryset(cls, queryset, info):
        return queryset


class ValidationMessageGQLType(graphene.ObjectType):
    """
    This object is used for validation of user's input in forms (e.g. insuree code).
    """

    is_valid = graphene.Boolean()
    error_code = graphene.Int()
    error_message = graphene.String()


class UbaLinkTypeGQLType(graphene.ObjectType):
    """
    A credential a user may hold on a business object. Not an openIMIS role: the codes are
    declared by the modules through `core.uba_link_types`, so a client can offer a picker
    without knowing the roles of the deployment.
    """
    code = graphene.String(description="Stable code, what UserBusinessAccess.link_type stores")
    label = graphene.String(description="Human readable label")
    models = graphene.List(
        graphene.String,
        description="'<app_label>.<model>' labels the credential may be used on, empty meaning any",
    )
    params = graphene.JSONString(
        description="What the declaring module said about the credential beyond its models, "
                    "notably how it sits in the location tree (see core.uba_link_types)",
    )

    def resolve_label(self, info):
        return str(self.label)

    def resolve_params(self, info):
        return self.params or {}


class UserBusinessAccessGQLType(ScopedQuerysetMixin, DjangoObjectType):
    """A user linked to one business object under one credential."""
    business_object_model = graphene.String(
        description="'<app_label>.<model>' of the linked business object")
    link_type_label = graphene.String(description="Label of the link type, from the registry")
    object_uuid = graphene.String(
        description="uuid of the linked business object, null when its model has none: "
                    "object_id is its primary key, while clients reference objects by uuid")

    class Meta:
        model = UserBusinessAccess
        interfaces = (graphene.relay.Node,)
        fields = (
            "id", "uuid", "user", "object_id", "link_type",
            "active", "date_valid_from", "date_valid_to",
        )
        filter_fields = {
            "id": ["exact"],
            "uuid": ["exact"],
            "link_type": ["exact", "iexact", "icontains", "in"],
            "object_id": ["exact", "in"],
            "active": ["exact"],
            "date_valid_from": ["exact", "lt", "lte", "gt", "gte"],
            "date_valid_to": ["exact", "lt", "lte", "gt", "gte", "isnull"],
            "user__id": ["exact"],
            "user__username": ["exact", "icontains"],
            "content_type__app_label": ["exact"],
            "content_type__model": ["exact", "iexact"],
        }
        connection_class = ExtendedConnection

    def resolve_business_object_model(self, info):
        return self.model_label

    def resolve_object_uuid(self, info):
        model = self.content_type.model_class() if self.content_type else None
        if model is None or not any(field.name == "uuid" for field in model._meta.fields):
            return None
        if model._meta.pk.name == "uuid":
            return self.object_id
        uuid = model.objects.filter(pk=self.object_id).values_list("uuid", flat=True).first()
        return str(uuid) if uuid is not None else None

    def resolve_link_type_label(self, info):
        from core.uba_link_types import get_uba_link_type
        link_type = get_uba_link_type(self.link_type)
        return str(link_type.label) if link_type else self.link_type
