import decimal
import json
import logging
import re
import sys
import uuid

import graphene
from jwt import InvalidTokenError
from django.utils.translation import gettext as _
from copy import copy
from datetime import datetime as py_datetime

from graphene_django import DjangoObjectType
from functools import partial
from promise import Promise

from functools import reduce
from django.utils.translation import gettext_lazy
from graphql.error import GraphQLError

from core.gql.enum_values import enum_values
from graphene.types.generic import GenericScalar
from graphql_jwt.mutations import JSONWebTokenMutation, mixins
from graphql_jwt.decorators import login_required
from graphql_jwt.refresh_token.decorators import ensure_refresh_token
from graphql_jwt.refresh_token.shortcuts import get_refresh_token
from graphql_jwt.settings import jwt_settings
from graphql_jwt import exceptions as jwt_exceptions
from graphql_jwt.utils import get_credentials, get_payload
import graphene_django_optimizer as gql_optimizer
from core.services import (
    create_or_update_interactive_user,
    create_or_update_core_user,
    create_or_update_officer,
    create_or_update_claim_admin,
    change_user_password,
    reset_user_password,
    set_user_password,
    sign_out_everywhere,
    open_admin_session,
    wait_for_mutation,
)
from core.mutation_log_secrets import contains_secret, scrub_secrets
from core.tasks import openimis_mutation_async
from core import prefix_filterset
from core.gql import ScopedQuerysetMixin, legacy_row_filters, row_filter_arguments
from core.models.row_filters import Audits, Validity
from core.data_masking import anonymize_gql
from core.auth import recovery, revocation
from core.auth.login import SecondFactorError, authenticate_login
from django import dispatch
from django.conf import settings
from django.contrib.auth import logout as django_logout
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError, PermissionDenied
from core.gql_errors import (
    AuthenticationRequired,
    CodedGraphQLError,
    CsrfTokenInvalid,
    LockedOut,
    safe_error_message,
)
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, IntegrityError, transaction, models
from django.db.models import Q, Count
from django.db.models.expressions import RawSQL
from django.http import HttpRequest
from django.middleware.csrf import get_token
from django.utils import translation
from django.utils.timezone import now
from graphene.utils.str_converters import to_snake_case, to_camel_case
from graphene_django.filter import DjangoFilterConnectionField
import graphql_jwt
from axes.handlers.database import AxesDatabaseHandler
from axes.models import AccessAttempt
from typing import List, Dict, Any

from core.apps import CoreConfig
from core.user_types import (
    UT_INTERACTIVE,
    UT_TECHNICAL,
    UT_OFFICER,
    UT_CLAIM_ADMIN,
    UserTypeEnum,
)
from core.custom_filters import CustomFilterWizardStorage
from core.gql_queries import (
    RoleGQLType,
    RoleRightGQLType,
    UserGQLType,
    InteractiveUserGQLType,
    LanguageGQLType,
    CustomFilterGQLType,
    ModulePermissionsListGQLType,
    OfficerGQLType,
    PermissionOpenImisGQLType,
    ModulePermissionGQLType,
    CustomFilterOptionGQLType,
    MaxLengthConstraintsGQLType,
    UbaLinkTypeGQLType,
    UserBusinessAccessGQLType,
)
from core.utils import (  # noqa: 401
    ExtendedConnection,
    collect_all_gql_permissions,
    filter_validity
)
from core.cache_control import invalidate_role_rights
from core.models import (
    ModuleConfiguration,
    Notification,
    FieldControl,
    MutationLog,
    Language,
    RoleMutation,
    UserMutation,
    User,
    InteractiveUser,
    TechnicalUser,
    Role,
    RoleRight,
    ClaimAdmin,
    UserBusinessAccess,
)
from core.services.roleServices import check_role_unique_name
from core.services.userServices import check_user_unique_email
from core.validation.obligatoryFieldValidation import (
    validate_payload_for_obligatory_fields,
)
from location.gql_queries import HealthFacilityGQLType
from django.apps import apps

MAX_SMALLINT = 32767
MIN_SMALLINT = -32768
WEBAPP_EXPECTED_REQUESTED_WITH = "webapp"
DEFAULT_ROWS_PER_PAGE_JSON_EXT_KEY = "default_rows_per_page"

core = sys.modules["core"]

logger = logging.getLogger(__name__)


def validate_default_rows_per_page(value):
    return


class SmallInt(graphene.Int):
    """
    This represents a small Integer, with values ranging from -32768 to +32767
    """

    @staticmethod
    def coerce_int(value):
        res = super().coerce_int(value)
        if MIN_SMALLINT <= res <= MAX_SMALLINT:
            return res
        else:
            return None

    serialize = coerce_int
    parse_value = coerce_int

    @staticmethod
    def parse_literal(ast):
        result = graphene.Int.parse_literal(ast)
        if result is not None and MIN_SMALLINT <= result <= MAX_SMALLINT:
            return result
        else:
            return None


MAX_TINYINT = 255
MIN_TINYINT = 0


class TinyInt(graphene.Int):
    """
    This represents a tiny Integer (8 bit), with values ranging from 0 to 255
    """

    @staticmethod
    def coerce_int(value):
        res = super().coerce_int(value)
        if MIN_TINYINT <= res <= MAX_TINYINT:
            return res
        else:
            return None

    serialize = coerce_int
    parse_value = coerce_int

    @staticmethod
    def parse_literal(ast):
        result = graphene.Int.parse_literal(ast)
        if result is not None and MIN_TINYINT <= result <= MAX_TINYINT:
            return result
        else:
            return None


class ParsedJSONString(graphene.JSONString):
    """
    This type automatically converts keys of json object between camel case (to be used in serialized strings)
    and snake case (to fit Python objects).
    """

    @staticmethod
    def parse_keys(input_dict, key_parser):
        if isinstance(input_dict, dict):
            return {
                key_parser(k): (
                    ParsedJSONString.parse_keys(v, key_parser)
                    if isinstance(v, dict)
                    else v
                )
                for k, v in input_dict.items()
            }

    @staticmethod
    def serialize(dt):
        return ParsedJSONString.parse_keys(
            graphene.JSONString.serialize(dt), to_camel_case
        )

    @staticmethod
    def parse_literal(node):
        return ParsedJSONString.parse_keys(
            graphene.JSONString.parse_literal(node), to_snake_case
        )

    @staticmethod
    def parse_value(value):
        return ParsedJSONString.parse_keys(
            graphene.JSONString.parse_value(value), to_snake_case
        )


def _check_csrf_token(request):
    user_agent = request.headers.get("User-Agent", "")
    mode = str(getattr(settings, "MODE", "")).lower()
    is_testing = getattr(settings, "IS_TESTING", False)
    if not (mode == 'dev' or is_testing or any(
        bypass in user_agent
        for bypass in getattr(settings, "USER_AGENT_CSRF_BYPASS", [])
    )):
        # .get(), not [...]: a missing token is the common case (expired or
        # fresh session) and used to surface as KeyError('csrftoken'), which
        # told the client nothing and never matched the message below.
        session_csrf = (getattr(request, "session", None) or {}).get("csrftoken")
        request_csrf = request.META.get("HTTP_X_CSRFTOKEN")
        if not session_csrf or not request_csrf or session_csrf != request_csrf:
            raise CsrfTokenInvalid("CSRF token missing or incorrect.")


class OpenIMISJSONEncoder(DjangoJSONEncoder):
    def default(self, o):
        if isinstance(o, HttpRequest):
            if o.user:
                return f"HTTP_user: {o.user.id}"
            else:
                return None
        if isinstance(o, decimal.Decimal):
            return float(o)
        return super().default(o)


_mutation_signal_params = [
    "user",
    "mutation_module",
    "mutation_class",
    "mutation_log_id",
    "data",
]
signal_mutation = dispatch.Signal(_mutation_signal_params)
signal_mutation_module_validate = {}
signal_mutation_module_before_mutating = {}
signal_mutation_module_after_mutating = {}

for module in sys.modules:
    signal_mutation_module_validate[module] = dispatch.Signal(_mutation_signal_params)
    signal_mutation_module_before_mutating[module] = dispatch.Signal(
        _mutation_signal_params
    )
    signal_mutation_module_after_mutating[module] = dispatch.Signal(
        _mutation_signal_params + ["error_messages"]
    )


class OpenIMISMutation(graphene.relay.ClientIDMutation):
    """
    This class is the generic Mutation for openIMIS. It will save the mutation content into the MutationLog,
    submit it to validation, perform the potentially asynchronous mutation itself and update the MutationLog status.
    """

    class Meta:
        abstract = True

    internal_id = graphene.Field(graphene.String)
    client_mutation_id = graphene.Field(graphene.String)
    status = graphene.Field(graphene.Int)
    success = graphene.Field(graphene.Boolean)
    error = graphene.Field(graphene.String)
    message = graphene.Field(graphene.String)
    metadata = GenericScalar(
        description="Metadata dictionary containing the mutated entity details or input parameters."
    )

    class Input:
        client_mutation_label = graphene.String(max_length=255, required=False)
        client_mutation_details = graphene.List(graphene.String)
        mutation_extensions = ParsedJSONString(
            description="Extension data to be used by signals. Will not be pushed to mutation implementation."
        )

    @classmethod
    def coerce_mutation_data(cls, input_data, input_class=None):
        if input_class is None:
            input_class = cls.Input
        coerced_data = {}

        if not isinstance(input_data, dict):
            logger.debug(f"Expected input_data to be a dict but got {type(input_data)}")
            return input_data

        # Iterate through the input data dictionary
        for key, value in input_data.items():
            if hasattr(input_class, key):
                # Get the field type from the input class
                field = getattr(input_class, key)
                # If the field type is List and the value is a list
                if field.__class__ == graphene.List and isinstance(value, list):
                    # Check if the list items need coercion
                    inner_type = field.of_type
                    coerced_list = []
                    for item in value:
                        if isinstance(inner_type, graphene.types.enum.EnumMeta):
                            coerced_list.append(
                                item
                            )  # Append the item directly for enums
                        elif isinstance(item, str):
                            if type(inner_type) is not graphene.types.structures.NonNull:
                                coerced_list.append(inner_type.parse_value(item))
                            else:
                                coerced_list.append(item)
                        elif (
                            inner_type.__class__
                            == graphene.utils.subclass_with_meta.SubclassWithMeta_Meta
                            and getattr(inner_type._meta, 'name', '') != "Int"
                        ):
                            coerced_list.append(
                                cls.coerce_mutation_data(item, input_class=inner_type)
                            )
                        else:
                            coerced_list.append(item)
                    coerced_data[key] = coerced_list
                elif field.__class__ == graphene.types.field.Field and isinstance(
                    field.type, graphene.types.enum.EnumMeta
                ):
                    # If the field type is Enum
                    if value is not None and hasattr(field.type, value):
                        coerced_data[key] = str(getattr(field.type, value).value)
                    else:
                        coerced_data[key] = value
                elif (
                    field.__class__ == graphene.types.field.Field
                    and isinstance(field.type, graphene.types.structures.NonNull)
                    and isinstance(field.type._of_type, graphene.types.enum.EnumMeta)
                ):
                    # If the field type is Enum
                    if value is not None and hasattr(field.type._of_type, value):
                        coerced_data[key] = str(
                            getattr(field.type._of_type, value).value
                        )
                    else:
                        coerced_data[key] = value
                elif field.__class__ == graphene.types.field.Field:
                    coerced_data[key] = cls.coerce_mutation_data(
                        value, input_class=field._type
                    )
                elif isinstance(value, str):
                    coerced_data[key] = field.parse_value(value)
                else:
                    coerced_data[key] = value
            else:
                logger.debug(f"key {key} not in {cls.__name__}")
                coerced_data[key] = value

        return coerced_data

    @classmethod
    def async_mutate(cls, user, **data) -> List[Dict[str, Any]]:
        """
        This method has to be overridden in the subclasses to implement the actual mutation.
        The response should contain a boolean for success and an error message that will be saved into the DB
        :param user: contains the logged user or None
        :param data: all parameters passed to the mutation
        :return: error_message if None is returned, the response is considered to be a success
        """
        pass

    @classmethod
    def run_in_transaction(cls, user, mutation_log_id, signal_data, mutation_data):
        """
        Send the module's before_mutating signal, then run async_mutate, in one
        transaction. Used by the synchronous path and by the async worker.

        The before_mutating receivers (e.g. contribution and payment cascading
        a policy deletion) change data before async_mutate has checked the
        caller's rights. Sharing the transaction means their changes only
        survive when the mutation succeeds: if async_mutate raises or returns
        errors (which is how most mutations report a refusal), everything done
        here is rolled back.

        When the signal has no receiver, nothing changes: async_mutate keeps
        its previous semantics, including committing the part of a bulk
        operation that succeeded before an error was returned.

        The block is a savepoint: should the mutation leave the transaction
        broken (a database error, raised or caught by the service itself),
        exiting it rolls the savepoint back and resets
        connection.needs_rollback, so the caller can still write the mutation
        log status. Without it that write raises TransactionManagementError
        and the log stays in RECEIVED status for ever.

        :param signal_data: the mutation input as the receivers expect it
        :param mutation_data: the coerced input passed to async_mutate
        :return: whatever async_mutate returned
        """
        before_mutating = signal_mutation_module_before_mutating[cls._mutation_module]
        has_receivers = before_mutating.has_listeners(sender=cls)
        with transaction.atomic():
            if has_receivers:
                # Their return value is not used, as before: a receiver that
                # must refuse a mutation belongs on the validate signal.
                before_mutating.send(
                    sender=cls,
                    mutation_log_id=mutation_log_id,
                    data=signal_data,
                    user=user,
                    mutation_module=cls._mutation_module,
                    mutation_class=cls.__name__,
                )
                logger.debug(
                    "[OpenIMISMutation %s] before mutate signal sent", mutation_log_id
                )
            messages = cls.async_mutate(user, **mutation_data)
            if has_receivers and cls._is_failure(messages, mutation_data):
                logger.debug(
                    "[OpenIMISMutation %s] failed, rolling back the before mutate changes",
                    mutation_log_id,
                )
                transaction.set_rollback(True)
        return messages

    @staticmethod
    def _is_failure(messages, mutation_data):
        """
        Whether async_mutate reported a failure. Matches how
        mutate_and_get_payload decides between mark_as_successful and
        mark_as_failed: anything truthy is an error, except the dict an
        autogenerate mutation returns.
        """
        if mutation_data.get("autogenerate", False) and isinstance(messages, Dict):
            return False
        return bool(messages)

    @classmethod
    def mutate_and_get_payload(cls, root, info, **data):
        # Enum inputs as values, as graphene 2 passed them, also when the mutation
        # is executed without the GraphQL view's middleware (graphene.test.Client).
        data = enum_values(data)
        request = getattr(info, "context", None)

        _check_csrf_token(request)

        # Reject before anything is persisted or queued.
        #
        # Every OpenIMISMutation requires an authenticated user, but each one
        # checks inside async_mutate -- which runs *after* the MutationLog row
        # below is written and, when async_mutations is on (the default
        # whenever MODE=prod), after a Celery job has been queued for it. An
        # anonymous caller could therefore make the server write a row whose
        # json_content/client_mutation_details it controls, and occupy a
        # worker, once per request and without credentials.
        #
        # graphql_jwt's JWT_ALLOW_ANY_CLASSES lists the operations that may run
        # anonymously; no OpenIMISMutation is among them, so this gate is
        # unconditional. AuthenticationRequired is a JSONWebTokenError, which
        # the GraphQL view maps to HTTP 401.
        user = getattr(request, "user", None)
        if (
            user is None
            or getattr(user, "is_anonymous", True)
            or not getattr(user, "id", None)
        ):
            raise AuthenticationRequired()
        carries_secret = contains_secret(data)
        logged_data = scrub_secrets(data) if carries_secret else data
        logged_details = data.get("client_mutation_details")
        if carries_secret:
            logged_details = scrub_secrets(logged_details)

        mutation_log = MutationLog.objects.create(
            json_content=json.dumps(logged_data, cls=OpenIMISJSONEncoder),
            user_id=info.context.user.id if info.context.user else None,
            client_mutation_id=data.get("client_mutation_id"),
            client_mutation_label=data.get("client_mutation_label"),
            client_mutation_details=(
                json.dumps(logged_details, cls=OpenIMISJSONEncoder)
                if logged_details
                else None
            ),
        )
        logger.debug(
            "OpenIMISMutation: saved as %s, type: %s, label: %s",
            mutation_log.id,
            cls.__name__,
            mutation_log.client_mutation_label,
        )
        if (
            info
            and info.context
            and info.context.user
            and not info.context.user.is_anonymous
        ):
            lang = info.context.user.language
            if isinstance(lang, Language):
                translation.activate(lang.code)
            else:
                translation.activate(lang)

        try:
            logger.debug("[OpenIMISMutation %s] Sending signals", mutation_log.id)
            results = signal_mutation.send(
                sender=cls,
                mutation_log_id=mutation_log.id,
                data=data,
                user=info.context.user,
                mutation_module=cls._mutation_module,
                mutation_class=cls.__name__,
            )
            results.extend(
                signal_mutation_module_validate[cls._mutation_module].send(
                    sender=cls,
                    mutation_log_id=mutation_log.id,
                    data=data,
                    user=info.context.user,
                    mutation_module=cls._mutation_module,
                    mutation_class=cls.__name__,
                )
            )
            errors = [err for r in results for err in r[1]]
            logger.debug(
                "[OpenIMISMutation %s] signals sent, got errors back: %d",
                mutation_log.id,
                len(errors),
            )
            if errors:
                mutation_log.mark_as_failed(json.dumps(errors))
                return cls(
                    internal_id=mutation_log.id,
                    client_mutation_id=mutation_log.client_mutation_id,
                    status=mutation_log.status,
                    success=False,
                    error=mutation_log.error,
                    message=mutation_log.client_mutation_label or mutation_log.error,
                    # The front end receives the input echoed back; it must not
                    # find there the password it has just sent - the response
                    # travels through access logs, proxies and error reporters.
                    metadata=scrub_secrets(data) if data else None,
                )

            # The before_mutating receivers are not sent here: they run in the
            # same transaction as async_mutate (see run_in_transaction), in
            # the request or in the worker, so a refused or failed mutation
            # leaves none of their changes behind.
            #
            # What the mutation returned, merged into the log's metadata below.
            # Only the synchronous branch has one: an async mutation runs later.
            messages = None
            if core.async_mutations and not carries_secret:
                logger.debug(
                    "[OpenIMISMutation %s] Sending async mutation", mutation_log.id
                )
                openimis_mutation_async.delay(
                    mutation_log.id, cls._mutation_module, cls.__name__
                )
            else:
                logger.debug("[OpenIMISMutation %s] mutating...", mutation_log.id)
                try:
                    # mutation_data = data.copy()
                    mutation_data = cls.coerce_mutation_data(
                        json.loads(json.dumps(data, cls=OpenIMISJSONEncoder))
                    )  # data.copy()
                    mutation_data.pop("mutation_extensions", None)
                    messages = cls.run_in_transaction(
                        info.context.user if info.context and info.context.user else None,
                        mutation_log.id,
                        data,
                        mutation_data,
                    )
                    # TODO this code is necessary for autogenerate functionality to work
                    # TODO General mutation code should be reworked
                    if mutation_data.get("autogenerate", False) and isinstance(
                        messages, Dict
                    ):
                        data.update(messages)
                        error_messages = None
                    else:
                        error_messages = messages
                    if not error_messages:
                        logger.debug(
                            "[OpenIMISMutation %s] marked as successful",
                            mutation_log.id,
                        )
                        mutation_log.mark_as_successful()
                    else:
                        exceptions = [
                            message.pop("exc")
                            for message in error_messages
                            if "exc" in message
                        ]
                        errors_json = json.dumps(error_messages)
                        logger.error(
                            "[OpenIMISMutation %s] marked as failed: %s",
                            mutation_log.id,
                            errors_json,
                        )
                        for exc in exceptions:
                            logger.error(
                                "[OpenIMISMutation %s] Exception:",
                                mutation_log.id,
                                exc_info=exc,
                            )
                        mutation_log.mark_as_failed(errors_json)
                except Exception as exc:
                    logger.error("async_mutate threw an exception. It should have gotten this far.", exc_info=exc)
                    # the after_mutating receivers expect a list of messages,
                    # not the exception itself
                    error_messages = [
                        {"message": f"The mutation threw a {type(exc).__name__}"}
                    ]
                    # Record the failure of the mutation but don't include details for security reasons
                    mutation_log.safe_mark_as_failed(
                        f"The mutation threw a {type(exc)}, check logs for details")
                logger.debug(
                    "[OpenIMISMutation %s] send post mutation signal", mutation_log.id
                )
                signal_mutation_module_after_mutating[cls._mutation_module].send(
                    sender=cls,
                    mutation_log_id=mutation_log.id,
                    data=data,
                    user=info.context.user,
                    mutation_module=cls._mutation_module,
                    mutation_class=cls.__name__,
                    error_messages=error_messages,
                )
        except Exception as exc:
            logger.error(
                f"Exception while processing mutation id {mutation_log.id}",
                exc_info=exc
            )
            # mutation_log.error is returned to the client, so an unexpected
            # exception must not carry its text out of here -- the inner
            # handler above already withholds details for the same reason.
            # The full exception is in the log line just above.
            mutation_log.safe_mark_as_failed(safe_error_message(exc))

        metadata = {}
        try:
            if mutation_log.json_content:
                metadata = json.loads(mutation_log.json_content)
            elif data:
                metadata = json.loads(json.dumps(data, cls=OpenIMISJSONEncoder))
            if isinstance(messages, dict):
                metadata.update(messages)
            elif isinstance(messages, models.Model):
                if hasattr(messages, "uuid"):
                    metadata["uuid"] = str(messages.uuid)
                if hasattr(messages, "id") and not metadata.get("id"):
                    metadata["id"] = messages.id

            if isinstance(metadata, dict):
                if not metadata.get("uuid"):
                    if data.get("uuid"):
                        metadata["uuid"] = str(data.get("uuid"))
                    elif isinstance(messages, dict) and messages.get("uuid"):
                        metadata["uuid"] = str(messages.get("uuid"))
                    else:
                        for rel in mutation_log._meta.related_objects:
                            rel_name = rel.get_accessor_name()
                            if hasattr(mutation_log, rel_name):
                                rel_mgr = getattr(mutation_log, rel_name)
                                first_link = rel_mgr.first() if hasattr(rel_mgr, "first") else None
                                if first_link:
                                    for f in first_link._meta.fields:
                                        if f.is_relation and f.name != "mutation":
                                            linked_obj = getattr(first_link, f.name, None)
                                            if linked_obj and hasattr(linked_obj, "uuid"):
                                                metadata["uuid"] = str(linked_obj.uuid)
                                                break
                                    if metadata.get("uuid"):
                                        break
                if metadata:
                    # This rewrite happens after the move to a terminal state, so
                    # after the secrets have been masked (`_secret_free_fields`).
                    # `metadata` most often comes from the already masked
                    # `json_content`, but not always: the `elif data` branch above
                    # starts again from the raw input, and `messages` is merged
                    # into it. So mask again at write time, so that this path
                    # cannot reintroduce what the masking has just removed.
                    metadata = scrub_secrets(metadata)
                    mutation_log.json_content = json.dumps(metadata, cls=OpenIMISJSONEncoder)
                    MutationLog.objects.filter(id=mutation_log.id).update(json_content=mutation_log.json_content)
        except Exception as exc:
            # Metadata is best-effort: the mutation itself already succeeded or
            # failed above, so don't fail the response over it -- but don't
            # discard the reason silently either.
            logger.warning(
                "[OpenIMISMutation %s] could not assemble metadata",
                mutation_log.id,
                exc_info=exc,
            )

        return cls(
            internal_id=mutation_log.id,
            client_mutation_id=mutation_log.client_mutation_id,
            status=mutation_log.status,
            success=(mutation_log.status == MutationLog.SUCCESS),
            error=mutation_log.error,
            message=mutation_log.client_mutation_label or (
                mutation_log.error if mutation_log.status == MutationLog.ERROR else None
            ),
            metadata=scrub_secrets(metadata) if metadata else None,
        )


class FieldControlGQLType(DjangoObjectType):
    class Meta:
        model = FieldControl


class ModuleConfigurationGQLType(DjangoObjectType):
    class Meta:
        model = ModuleConfiguration


class AuthenticatedNodeField(graphene.relay.node.NodeField):
    """
    The relay ``node(id:)`` field, refused to anonymous callers.

    ``node`` reaches every type that implements the relay Node interface by
    global id, through the type's ``get_node``. A type without row security
    (no ``ScopedQuerysetMixin`` and ``row_scope``) answers any id, and most
    resolvers that would otherwise refuse an anonymous caller are bypassed.
    Requiring an authenticated user here closes that for every type at once,
    as ``OrderedDjangoFilterConnectionField.resolve_queryset`` does for
    connections; which rows an authenticated caller reaches is still up to
    each type's row security.
    """

    def wrap_resolve(self, parent_resolver):
        resolve_node = super().wrap_resolve(parent_resolver)

        def resolve(root, info, **kwargs):
            user = getattr(getattr(info, "context", None), "user", None)
            if user is None or not user.is_authenticated:
                raise AuthenticationRequired()
            return resolve_node(root, info, **kwargs)

        return resolve


def node_field(*args, **kwargs):
    """``graphene.relay.Node.Field()`` for authenticated callers only."""
    return AuthenticatedNodeField(graphene.relay.Node, *args, **kwargs)


class OrderedDjangoFilterConnectionField(DjangoFilterConnectionField):
    """
    Adapted from https://github.com/graphql-python/graphene/issues/251
    And then adapted by Alok Ramteke on my (Eric Darchis)' stackoverflow question:
    https://stackoverflow.com/questions/57478464/django-graphene-relay-order-by-orderingfilter/61543302
    Substituting:
    `mutation_logs = DjangoFilterConnectionField(MutationLogGQLType)`
    with:
    ```
    mutation_logs = OrderedDjangoFilterConnectionField(MutationLogGQLType,
        orderBy=graphene.List(of_type=graphene.String))
    ```
    """

    @classmethod
    def _filter_order_by(cls, order_by: str) -> str:
        if order_by:
            return re.sub("[^\\w\\-,+]", "", order_by)
        else:
            return order_by

    @classmethod
    @anonymize_gql()
    def resolve_connection(cls, connection, args, iterable, max_limit=None, user=None):
        return super(DjangoFilterConnectionField, cls).resolve_connection(
            connection, args, iterable, max_limit
        )

    @classmethod
    def connection_resolver(
        cls,
        resolver,
        connection,
        default_manager,
        queryset_resolver,
        max_limit,
        enforce_first_or_last,
        root,
        info,
        **args,
    ):
        first = args.get("first")
        last = args.get("last")
        offset = args.get("offset")
        before = args.get("before")

        if enforce_first_or_last:
            assert first or last, (
                "You must provide a `first` or `last` value to properly paginate the `{}` connection."
            ).format(info.field_name)

        if max_limit:
            if first:
                assert first <= max_limit, (
                    "Requesting {} records on the `{}` connection exceeds the `first` limit of {} records."
                ).format(first, info.field_name, max_limit)
                args["first"] = min(first, max_limit)

            if last:
                assert last <= max_limit, (
                    "Requesting {} records on the `{}` connection exceeds the `last` limit of {} records."
                ).format(last, info.field_name, max_limit)
                args["last"] = min(last, max_limit)

        if offset is not None:
            assert before is None, (
                """
                You can't provide a `before` value at the same time as an `offset` value
                 to properly paginate the `{}` connection.
                """
            ).format(info.field_name)

        # eventually leads to DjangoObjectType's get_queryset (accepts queryset)
        # or a resolve_foo (does not accept queryset)
        iterable = resolver(root, info, **args)
        if iterable is None:
            iterable = default_manager
        # thus the iterable gets refiltered by resolve_queryset
        # but iterable might be promise
        iterable = queryset_resolver(connection, iterable, info, args)
        on_resolve = partial(
            cls.resolve_connection,
            connection,
            args,
            max_limit=max_limit,
            user=info.context.user,
        )

        if Promise.is_thenable(iterable):
            return Promise.resolve(iterable).then(on_resolve)

        return on_resolve(iterable)

    @classmethod
    def orderBy(cls, qs, args):
        order = args.get("orderBy", None)
        if order:
            random_expression = (
                RawSQL("NEWID()", params=[])
                if settings.MSSQL
                else RawSQL("RANDOM()", params=[])
            )
            if type(order) is str:
                if order == "?":
                    snake_order = random_expression
                else:
                    # due to https://github.com/advisories/GHSA-xpfp-f569-q3p2 we are aggressively filtering the orderBy
                    snake_order = to_snake_case(cls._filter_order_by(order))
            else:
                snake_order = [
                    (
                        to_snake_case(cls._filter_order_by(o))
                        if o != "?"
                        else random_expression
                    )
                    for o in order
                ]
            qs = qs.order_by(*snake_order)

        return qs

    @classmethod
    def resolve_queryset(
        cls, connection, iterable, info, args, filtering_args, filterset_class
    ):
        request = getattr(info, "context", None)

        if not info.context.user.is_authenticated:
            raise AuthenticationRequired()

        _check_csrf_token(request)

        # OP-3317: the connection's showHistory / isDeleted / validity-date arguments
        # reach Model.get_queryset as validity / audits (core.gql.row_filter_args)
        from core.gql.row_filter_args import row_filters_in_context
        with row_filters_in_context(info, args):
            qs = super(DjangoFilterConnectionField, cls).resolve_queryset(
                connection, iterable, info, args
            )
        filter_kwargs = {k: v for k, v in args.items() if k in filtering_args}

        filter = filterset_class(data=filter_kwargs, queryset=qs, request=info.context)

        # The condition below will throw an exception if the filter class has an error
        # Without that it will ignore the filter and display all the records
        if filter.errors:
            raise Exception(filter.errors)
        else:
            qs = filter.qs

        return OrderedDjangoFilterConnectionField.orderBy(qs, args)


class NotificationGQLType(ScopedQuerysetMixin, DjangoObjectType):
    """Row security (own, unexpired notifications) lives on Notification.get_queryset."""

    uuid = graphene.UUID(source="id", required=True)

    class Meta:
        model = Notification
        interfaces = (graphene.relay.Node,)
        filter_fields = {"id": ["exact"], "type": ["exact"], "read_at": ["isnull"]}
        connection_class = ExtendedConnection


class MarkNotificationsRead(graphene.Mutation):
    class Arguments:
        ids = graphene.List(graphene.UUID, required=True)

    updated_count = graphene.Int(required=True)

    @classmethod
    @login_required
    def mutate(cls, root, info, ids):
        updated = Notification.objects.filter(
            recipient=info.context.user,
            id__in=ids,
            read_at__isnull=True,
        ).update(read_at=now())
        return cls(updated_count=updated)


class MutationLogGQLType(DjangoObjectType):
    """
    This represents a requested mutation and its status.
    The "user" search filter is only available for super-users. Otherwise, the user is automatically set to the
    currently logged user.
    """

    class Meta:
        model = MutationLog
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "client_mutation_id": ["exact"],
            "client_mutation_label": ["exact"],
            "request_date_time": ["exact", "gte", "lte"],
            "status": ["exact", "gte"],
            "user": ["exact"],
        }
        connection_class = ExtendedConnection

    status = graphene.Field(
        graphene.Int,
        description=", ".join(
            [f"{pair[0]}: {pair[1]}" for pair in MutationLog.STATUS_CHOICES]
        ),
    )
    success = graphene.Field(graphene.Boolean)

    def resolve_success(self, info):
        return self.status == MutationLog.SUCCESS

    @classmethod
    def get_queryset(cls, queryset, info):
        user = info.context.user
        if user.is_anonymous:
            return queryset.none()
        if user.is_superuser:
            return queryset
        return queryset.filter(user=user)


class ClaimAdminGQLType(ScopedQuerysetMixin, DjangoObjectType):
    """
    Details about a Claim Administrator
    """

    class Meta:
        model = ClaimAdmin
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "uuid": ["exact"],
            "code": ["exact", "icontains"],
            "last_name": ["exact", "icontains"],
            "other_names": ["exact", "icontains"],
            **prefix_filterset(
                "health_facility__", HealthFacilityGQLType._meta.filter_fields
            ),
        }
        connection_class = ExtendedConnection


class Query(graphene.ObjectType):
    notifications = OrderedDjangoFilterConnectionField(
        NotificationGQLType,
        orderBy=graphene.List(of_type=graphene.String),
    )
    unread_notification_count = graphene.Int(required=True)

    module_configurations = graphene.List(
        ModuleConfigurationGQLType, validity=graphene.String(), layer=graphene.String()
    )

    max_length_constraints = graphene.Field(MaxLengthConstraintsGQLType)

    user_obligatory_fields = GenericScalar()
    eo_obligatory_fields = GenericScalar()

    mutation_logs = OrderedDjangoFilterConnectionField(
        MutationLogGQLType, orderBy=graphene.List(of_type=graphene.String)
    )

    def resolve_notifications(self, info, **kwargs):
        return NotificationGQLType.get_queryset(Notification.objects.all(), info)

    def resolve_unread_notification_count(self, info):
        return NotificationGQLType.get_queryset(
            Notification.objects.filter(read_at__isnull=True), info
        ).count()

    role = OrderedDjangoFilterConnectionField(
        RoleGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        is_system=graphene.Boolean(),
        role_right=graphene.Int(),
        system_role_id=graphene.Int(),
        **row_filter_arguments(),
        client_mutation_id=graphene.String(),
        str=graphene.String(description="Text search on any field"),
    )

    role_right = OrderedDjangoFilterConnectionField(
        RoleRightGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        validity=graphene.Date(),
        max_limit=None,
        **row_filter_arguments(),
    )

    user_business_access = OrderedDjangoFilterConnectionField(
        UserBusinessAccessGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        client_mutation_id=graphene.String(),
        description="UserBusinessAccess links: everybody's with the UBA query right, "
                    "otherwise the caller's own valid links",
    )

    uba_link_types = graphene.List(
        UbaLinkTypeGQLType,
        business_object_model=graphene.String(
            required=False,
            description="Restrict to the credentials usable on that '<app_label>.<model>'"),
        description="The credentials a user may hold on a business object, from the module registry",
    )

    interactiveUsers = OrderedDjangoFilterConnectionField(
        InteractiveUserGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        validity=graphene.Date(),
        show_history=graphene.Boolean(),
        client_mutation_id=graphene.String(),
    )

    users = OrderedDjangoFilterConnectionField(
        UserGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        validity=graphene.Date(),
        client_mutation_id=graphene.String(),
        last_name=graphene.String(description="partial match, case insensitive"),
        other_names=graphene.String(description="partial match, case insensitive"),
        phone=graphene.String(description="exact match on phone number"),
        email=graphene.String(description="exact match on email address"),
        role_id=graphene.Int(),
        roles=graphene.List(of_type=graphene.Int),
        health_facility_id=graphene.Int(
            description="Base health facility ID (not UUID!)"
        ),
        region_id=graphene.Int(),
        region_ids=graphene.List(of_type=graphene.Int),
        district_id=graphene.Int(),
        municipality_id=graphene.Int(),
        village_id=graphene.Int(),
        birth_date_from=graphene.Date(),
        birth_date_to=graphene.Date(),
        user_types=graphene.List(of_type=UserTypeEnum),
        language=graphene.String(),
        showHistory=graphene.Boolean(),
        showDeleted=graphene.Boolean(),
        str=graphene.String(
            description="text search that will check username, last name, other names and email"
        ),
        description="This interface provides access to the various types of users in openIMIS. The main resource"
        "is limited to a username and refers either to a TechnicalUser or InteractiveUser. Only the latter"
        "is exposed in GraphQL. There are also optional links to ClaimAdministrator and Officer depending"
        "on the setup. BEWARE, fetching these links is costly as there is no direct database link between"
        "these entities and there are retrieved one by one. Do not fetch them for large lists if you can"
        "avoid it. The showHistory is acting on the InteractiveUser, avoid mixing with Officer or "
        "ClaimAdmin.",
        parent_location=graphene.String(),
        parent_location_level=graphene.Int(),
    )
    claim_admins = OrderedDjangoFilterConnectionField(
        ClaimAdminGQLType,
        search=graphene.String(),
        region_uuid=graphene.String(),
        district_uuid=graphene.String(),
        **row_filter_arguments(),
    )
    user = graphene.Field(UserGQLType)

    enrolment_officers = OrderedDjangoFilterConnectionField(
        OfficerGQLType,
        str=graphene.String(
            description="text search that will check username, last name, other names and email"
        ),
        **row_filter_arguments(),
    )

    substitution_enrolment_officers = OrderedDjangoFilterConnectionField(
        OfficerGQLType,
        villages_uuids=graphene.List(
            graphene.NonNull(graphene.String),
            description="List of villages to be required for substituion officers",
        ),
        officer_uuid=graphene.String(
            required=False,
            description="Current officer uuid to be excluded from substitution list.",
        ),
        str=graphene.String(
            required=False,
            description="Query that will return possible EO replacements.",
        ),
        **row_filter_arguments(),
    )

    modules_permissions = graphene.Field(
        ModulePermissionsListGQLType,
    )

    custom_filters = graphene.Field(
        CustomFilterGQLType,
        module_name=graphene.Argument(graphene.String, required=True),
        object_type_name=graphene.Argument(graphene.String, required=True),
        uuid_of_object=graphene.Argument(graphene.String, required=False),
        additional_params=graphene.Argument(graphene.JSONString, required=False),
    )

    languages = graphene.List(LanguageGQLType)

    validate_username = graphene.Field(
        graphene.Boolean,
        username=graphene.String(required=True),
        description="Checks that the specified username is unique.",
    )

    validate_user_email = graphene.Field(
        graphene.Boolean,
        user_email=graphene.String(required=True),
        description="Checks that the specified user email is unique.",
    )

    validate_role_name = graphene.Field(
        graphene.Boolean,
        role_name=graphene.String(required=True),
        description="Checks that the specified role name is unique.",
    )

    username_length = graphene.Int()

    password_policy = graphene.Field(
        graphene.JSONString, description="Returns the password policy configuration."
    )

    def resolve_claim_admins(self, info, search=None, **kwargs):
        user = info.context.user
        if not user.has_perms(CoreConfig.gql_query_claim_administrator_perms):
            # Without the query right, a user is still allowed to see the claim
            # administrator they are themselves linked to: the frontend relies on
            # that entry to resolve the health facility of the logged-in user.
            claim_admin_id = getattr(user, "claim_admin_id", None)
            if claim_admin_id:
                own_claim_admin = Q(id=claim_admin_id)
            else:
                # tblUsers.ClaimAdminId is not always populated: InteractiveUser
                # .is_claim_admin resolves the link by login name instead, so fall
                # back to the same lookup rather than denying a genuine claim admin.
                login_name = getattr(user, "username", None)
                if not login_name:
                    raise PermissionDenied(_("unauthorized"))
                own_claim_admin = Q(code__iexact=login_name, has_login=True)
            # live claim admins unless isDeleted / showHistory say otherwise (OP-3317)
            legacy_row_filters(info, kwargs, validity=Validity.NOW)
            return ClaimAdmin.objects.filter(own_claim_admin)

        # Which administrators the user may see is ClaimAdmin.row_scope; the
        # district and region arguments only narrow that further.
        # the admins' own validity and row scope are applied by ClaimAdminGQLType ->
        # ClaimAdmin.get_queryset (OP-2029 / OP-3317): live ones unless asked otherwise
        legacy_row_filters(info, kwargs, validity=Validity.NOW)
        filters = []
        district_uuid = kwargs.get("district_uuid", None)
        region_uuid = kwargs.get("region_uuid", None)
        if district_uuid is not None:
            filters += [Q(health_facility__location__uuid=district_uuid)]
        elif region_uuid is not None:
            filters += [Q(health_facility__location__parent__uuid=region_uuid)]

        if search:
            filters += [
                Q(code__icontains=search)
                | Q(last_name__icontains=search)
                | Q(other_names__icontains=search)
            ]

        return ClaimAdmin.objects.filter(*filters)

    def resolve_username_length(self, info, **kwargs):
        if not info.context.user.has_perms(CoreConfig.gql_query_users_perms):
            raise PermissionDenied(_("unauthorized"))
        return CoreConfig.username_code_length

    def resolve_password_policy(self, info, **kwargs):
        return {
            "min_length": CoreConfig.password_min_length,
            "require_upper_case": CoreConfig.password_uppercase,
            "require_lower_case": CoreConfig.password_lowercase,
            "require_numbers": CoreConfig.password_digits,
            "require_special_characters": CoreConfig.password_symbols,
        }

    def resolve_validate_role_name(self, info, **kwargs):
        if not info.context.user.has_perms(CoreConfig.gql_query_roles_perms):
            raise PermissionDenied(_("unauthorized"))
        errors = check_role_unique_name(name=kwargs["role_name"])
        return False if errors else True

    def resolve_validate_username(self, info, **kwargs):
        if not info.context.user.has_perms(CoreConfig.gql_query_users_perms):
            raise PermissionDenied(_("unauthorized"))
        if User.objects.filter(username=kwargs["username"]).exists():
            return False
        else:
            return True

    def resolve_max_length_constraints(self, info):
        return MaxLengthConstraintsGQLType()

    def resolve_validate_user_email(self, info, **kwargs):
        if not info.context.user.has_perms(CoreConfig.gql_query_users_perms):
            raise PermissionDenied(_("unauthorized"))
        errors = check_user_unique_email(user_email=kwargs["user_email"])
        return False if errors else True

    def resolve_enrolment_officers(self, info, **kwargs):
        from .models import Officer

        if not info.context.user.has_perms(
            CoreConfig.gql_query_enrolment_officers_perms
        ):
            raise PermissionError("Unauthorized")

        search = kwargs.get("str")

        if search is not None:
            return gql_optimizer.query(
                Officer.objects.filter(
                    Q(code__icontains=search)
                    | Q(user__username__icontains=search)
                    | Q(last_name__icontains=search)
                    | Q(other_names__icontains=search)
                ).distinct(),
                info,
            )

    def resolve_substitution_enrolment_officers(self, info, **kwargs):
        from .models import Officer

        if not info.context.user.has_perms(
            CoreConfig.gql_query_enrolment_officers_perms
        ):
            raise PermissionError("Unauthorized")

        queryset = Officer.objects

        villages_uuids = kwargs.get("villages_uuids", None)
        if not villages_uuids:
            return []

        officer_uuid = kwargs.get("officer_uuid", None)
        if officer_uuid:
            queryset = queryset.exclude(uuid=officer_uuid)

        query_str = kwargs.get("str", None)
        if query_str:
            queryset = queryset.filter(
                Q(code__istartswith=query_str)
                | Q(last_name__istartswith=query_str)
                | Q(other_names__istartswith=query_str)
                | Q(email__istartswith=query_str)
            )

        return (
            queryset.prefetch_related("officer_villages")
            .annotate(nb_village=Count("officer_villages"))
            .filter(
                nb_village__gte=len(villages_uuids),
                officer_villages__location__uuid__in=villages_uuids,
                officer_villages__validity_to__isnull=True,
                officer_villages__location__validity_to__isnull=True,
            )
        )

    # graphene looks the resolver up by the attribute name as written: the field is
    # declared `interactiveUsers`, so `resolve_interactive_users` was never called
    # (OP-3320): no users right check, deleted users and history copies listed.
    def resolve_interactiveUsers(self, info, **kwargs):
        if not info.context.user.has_perms(CoreConfig.gql_query_users_perms):
            raise PermissionError("Unauthorized")
        filters = []
        query = InteractiveUser.objects

        client_mutation_id = kwargs.get("client_mutation_id", None)
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(
                Q(mutations__mutation__client_mutation_id=client_mutation_id)
            )

        show_history = kwargs.get("show_history", False)
        if not show_history and not kwargs.get("uuid", None):
            filters += InteractiveUser.filter_validity(**kwargs)

        return gql_optimizer.query(query.filter(*filters), info)

    def resolve_user(self, info):
        if info.context.user.is_authenticated:
            return info.context.user
        return None

    def resolve_user_obligatory_fields(self, info):
        if info.context.user.is_authenticated:
            return CoreConfig.fields_controls_user
        return None

    def resolve_eo_obligatory_fields(self, info):
        if info.context.user.is_authenticated:
            return CoreConfig.fields_controls_eo
        return None

    def resolve_users(
        self,
        info,
        email=None,
        last_name=None,
        other_names=None,
        phone=None,
        role_id=None,
        roles=None,
        health_facility_id=None,
        region_id=None,
        district_id=None,
        municipality_id=None,
        birth_date_from=None,
        birth_date_to=None,
        user_types=None,
        language=None,
        village_id=None,
        region_ids=None,
        parent_location=None,
        parent_location_level=None,
        **kwargs,
    ):
        user = info.context.user
        if not user.has_perms(CoreConfig.gql_query_users_perms):
            # Without the query right, a user is still allowed to see their own
            # record: the frontend reads the logged-in user profile through this
            # query. Anything else stays unauthorized.
            if user.is_anonymous or not getattr(user, "id", None):
                raise PermissionError("Unauthorized")
            return User.objects.filter(id=user.id)

        user_filters = [Q(t_user__isnull=True)]
        user_query = User.objects

        show_deleted = kwargs.get("showDeleted", False)
        if not show_deleted and not kwargs.get("id", None):
            # active_users_ids = [user.id for user in user_query if user.active]
            user_filters.append(Q(
                Q(i_user__isnull=True) | Q(*InteractiveUser.filter_validity(prefix="i_user__"))
            ))

        text_search = kwargs.get("str")  # Poorly chosen name, avoid of shadowing "str"
        if text_search:
            user_filters.append(Q(
                Q(username__icontains=text_search)
                | Q(i_user__last_name__icontains=text_search)
                | Q(officer__last_name__icontains=text_search)
                | Q(claim_admin__last_name__icontains=text_search)
                | Q(i_user__other_names__icontains=text_search)
                | Q(officer__other_names__icontains=text_search)
                | Q(claim_admin__other_names__icontains=text_search)
                | Q(i_user__email=text_search)
                | Q(officer__email=text_search)
                | Q(claim_admin__email_id=text_search)
            ))

        client_mutation_id = kwargs.get("client_mutation_id", None)
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            user_filters.append(
                Q(mutations__mutation__client_mutation_id=client_mutation_id)
            )

        if email:
            user_filters.append(Q(
                Q(i_user__email=email)
                | Q(officer__email=email)
                | Q(claim_admin__email_id=email)
            ))
        if phone:
            user_filters.append(Q(
                Q(i_user__phone=phone)
                | Q(officer__phone=phone)
                | Q(claim_admin__phone=phone)
            ))
        if last_name:
            user_filters.append(Q(
                Q(i_user__last_name__icontains=last_name)
                | Q(officer__last_name__icontains=last_name)
                | Q(claim_admin__last_name__icontains=last_name)
            ))
        if other_names:
            user_filters.append(Q(
                Q(i_user__other_names__icontains=other_names)
                | Q(officer__other_names__icontains=other_names)
                | Q(claim_admin__other_names__icontains=other_names)
            ))
        if language:
            user_filters.append(Q(i_user__language=language))
            # Language is not applicable to Office/ClaimAdmin
        if health_facility_id:
            user_filters.append(Q(
                Q(i_user__health_facility_id=health_facility_id)
                | Q(officer__location_id=health_facility_id)
                | Q(claim_admin__health_facility_id=health_facility_id)
            ))
        if birth_date_from:
            user_filters.append(Q(
                Q(officer__dob__gte=birth_date_from)
                | Q(officer__veo_dob__gte=birth_date_from)
                | Q(claim_admin__dob__gte=birth_date_from)
            ))
        if birth_date_to:
            user_filters.append(Q(
                Q(officer__dob__lte=birth_date_to)
                | Q(officer__veo_dob__lte=birth_date_to)
                | Q(claim_admin__dob__lte=birth_date_to)
            ))
        if role_id:
            user_filters.append(Q(
                Q(i_user__user_roles__role_id=role_id)
                & Q(i_user__user_roles__validity_to__isnull=True)
            ))
        if roles:
            user_filters.append(Q(
                Q(i_user__user_roles__role_id__in=roles)
                & Q(i_user__user_roles__validity_to__isnull=True)
            ))
        if parent_location and parent_location_level is not None:
            location_filters = {
                0: Q(i_user__userdistrict__location__parent__uuid=parent_location),
                1: Q(i_user__userdistrict__location__uuid=parent_location),
                2: Q(officer__officer_villages__location__parent__uuid=parent_location),
                3: Q(officer__officer_villages__location__uuid=parent_location),
            }
            user_filters.append(location_filters.get(parent_location_level, None))
        else:
            if region_id:
                user_filters.append(
                    Q(i_user__userdistrict__location__parent_id=region_id)
                )
            elif region_ids:
                user_filters.append(
                    Q(i_user__userdistrict__location__parent_id__in=region_ids)
                )

            if district_id:
                user_filters.append(Q(i_user__userdistrict__location_id=district_id))
            if municipality_id:
                user_filters.append(
                    Q(officer__officer_villages__location__parent_id=municipality_id)
                )
            if village_id:
                user_filters.append(
                    Q(officer__officer_villages__location_id=village_id)
                )

        if user_types:
            ut_conditions = {
                UT_INTERACTIVE: Q(i_user__isnull=False),
                UT_OFFICER: Q(officer__isnull=False),
                UT_TECHNICAL: Q(t_user__isnull=False),
                UT_CLAIM_ADMIN: Q(claim_admin__isnull=False),
            }
            user_filters.append(
                reduce(lambda a, b: a | b, [ut_conditions[x] for x in user_types])
            )

        # Do NOT use the query optimizer here ! It would make the t_user, officer etc as deferred fields if they are not
        # explicitly requested in the GraphQL response. However, this prevents the dynamic remapping of the User object.
        return user_query.filter(*user_filters).distinct()

    def resolve_role(self, info, **kwargs):
        if not info.context.user.has_perms(CoreConfig.gql_query_roles_perms):
            raise PermissionError("Unauthorized")
        filters = []
        query = Role.objects

        role_right = kwargs.get("role_right", None)
        if role_right:
            filters.append(
                Q(rights__validity_to__isnull=True, rights__right_id=role_right)
            )

        text_search = kwargs.get("str")
        if text_search:
            filters.append(Q(
                Q(name__icontains=text_search) | Q(alt_language__icontains=text_search)
            ))

        client_mutation_id = kwargs.get("client_mutation_id", None)

        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(
                Q(mutations__mutation__client_mutation_id=client_mutation_id)
            )

        # validity / audits are applied by Role.get_queryset (OP-2029 / OP-3317); the
        # legacy arguments keep their meaning: showHistory or a uuid lookup -> every row
        show_history = kwargs.get("show_history", False)
        legacy_row_filters(
            info, kwargs,
            validity=Validity.ALL if show_history or kwargs.get("uuid") else Validity.NOW,
            audits=Audits.ALL if show_history else None)

        is_system_role = kwargs.get("is_system", None)
        # check if we can use default filter validity
        if is_system_role is not None:
            if is_system_role:
                query = query.filter(is_system__gte=1)
            else:
                query = query.filter(is_system=0)

        if system_role_id := kwargs.get("system_role_id", None):
            query = query.filter(is_system=system_role_id)

        return gql_optimizer.query(query.filter(*filters), info)

    def resolve_user_business_access(self, info, **kwargs):
        """
        The links of everybody, or one's own.

        The query right gates the links of *other* users, which is an administration
        act. Reading the credentials one holds is not: a client cannot tell what it may
        offer without them, and they are the user's own data. So a user without the
        right gets a read only view of their own valid links instead of a denial.
        """
        user = info.context.user
        if not user.is_authenticated:
            raise AuthenticationRequired()
        if user.has_perms(CoreConfig.gql_query_user_business_access_perms):
            return gql_optimizer.query(UserBusinessAccess.objects.all(), info)
        # only the links that actually count: what the client sees is what grants
        return gql_optimizer.query(UserBusinessAccess.filter_for_user(user), info)

    def resolve_uba_link_types(self, info, business_object_model=None, **kwargs):
        """
        The registry itself: the codes the modules declared, carrying no data of anybody.
        Any authenticated user may read it, a client needs it to label the credentials it
        displays and to offer the ones a business object accepts.
        """
        if not info.context.user.is_authenticated:
            raise AuthenticationRequired()
        from core.uba_link_types import get_uba_link_types
        return get_uba_link_types(business_object_model)

    def resolve_role_right(self, info, **kwargs):
        if not info.context.user.has_perms(CoreConfig.gql_query_roles_perms):
            raise PermissionError("Unauthorized")
        if kwargs.get("validity") is not None:
            # "as of date": not expressible for a non-business model, kept here; the
            # model is told not to filter again
            legacy_row_filters(info, kwargs, validity=Validity.ALL, audits=Audits.ALL)
            return gql_optimizer.query(
                RoleRight.objects.filter(*RoleRight.filter_validity(**kwargs)), info)
        # live rights unless isDeleted / showHistory say otherwise (OP-3317)
        legacy_row_filters(info, kwargs, validity=Validity.NOW)
        return gql_optimizer.query(RoleRight.objects.all(), info)

    def resolve_modules_permissions(self, info, **kwargs):
        """
        GraphQL resolver to fetch permissions for all modules using the collected permissions dict.
        Requires 'gql_query_roles_perms' permission.
        """
        from core.apps import CoreConfig  # Import here to avoid circular imports

        if not info.context.user.has_perms(CoreConfig.gql_query_roles_perms):
            raise PermissionError("Unauthorized")

        permissions_dict = collect_all_gql_permissions()
        config = []
        for app, app_perms in permissions_dict.items():
            permissions = []
            for perm_name, perm_ids in app_perms.items():
                permissions.extend(
                    [
                        PermissionOpenImisGQLType(
                            perms_name=perm_name, perms_value=perm_id
                        )
                        for perm_id in perm_ids
                    ]
                )
            if permissions:  # Only add modules with permissions
                config.append(
                    ModulePermissionGQLType(module_name=app, permissions=permissions)
                )

        return ModulePermissionsListGQLType(module_perms_list=config)

    def resolve_custom_filters(self, info, **kwargs):
        user = info.context.user
        if type(user) is AnonymousUser or not user.id:
            raise PermissionError("Unauthorized")

        module_name, object_type_name, uuid_of_object, additional_params = (
            Query._obtain_params_from_custom_filter_graphql_query(**kwargs)
        )
        custom_filter_list_output = Query._obtain_definition_of_custom_filter_from_hub(
            module_name, object_type_name, uuid_of_object, additional_params
        )
        possible_filters = Query._build_possible_custom_filter_options(
            custom_filter_list_output
        )
        return CustomFilterGQLType(
            type=object_type_name,
            code=module_name,
            object_class_name=object_type_name,
            possible_filters=possible_filters,
        )

    @staticmethod
    def _obtain_params_from_custom_filter_graphql_query(**kwargs):
        module_name = kwargs.get("module_name", None)
        object_type_name = kwargs.get("object_type_name", None)
        uuid_of_object = kwargs.get("uuid_of_object", None)
        additional_params = kwargs.get("additional_params", None)
        return module_name, object_type_name, uuid_of_object, additional_params

    @staticmethod
    def _obtain_definition_of_custom_filter_from_hub(
        module_name, object_type_name, uuid_of_object, additional_params
    ):
        kwargs = {}
        if uuid_of_object is not None:
            kwargs["uuid"] = uuid_of_object
        if additional_params is not None:
            kwargs["additional_params"] = additional_params
        return CustomFilterWizardStorage.build_custom_filters_definition(
            module_name=module_name, object_type=object_type_name, **kwargs
        )

    @staticmethod
    def _build_possible_custom_filter_options(custom_filter_list_output):
        possible_filters = []
        for custom_filter in custom_filter_list_output:
            possible_filters.append(
                CustomFilterOptionGQLType(
                    field=custom_filter.field,
                    filter=custom_filter.filter,
                    type=custom_filter.type,
                )
            )
        return possible_filters

    def resolve_module_configurations(self, info, **kwargs):
        validity = kwargs.get("validity")
        # configuration is loaded before even the core module
        # the datetime is ALWAYS a Gregorian one
        # (whatever datetime is used in business modules)
        if validity is None:
            validity = py_datetime.now()
        else:
            d = re.split(r"\d", validity)
            validity = py_datetime(*[int("0" + x) for x in d][:6])
        # is_exposed indicates wherever a configuration
        # is safe to be accessible from api
        # DON'T EXPOSE (backend) configurations that contain credentials,...
        crits = (
            Q(is_disabled_until=None) | Q(is_disabled_until__lt=validity),
            Q(is_exposed=True),
        )
        layer = kwargs.get("layer")
        if layer is not None:
            crits = (*crits, Q(layer=layer))
        return ModuleConfiguration.objects.prefetch_related("controls").filter(*crits)

    def resolve_languages(self, info, **kwargs):
        if not info.context.user.is_authenticated:
            raise AuthenticationRequired()
        return Language.objects.order_by("sort_order").all()


class RoleBase:
    id = graphene.Int(required=False, read_only=True)
    uuid = graphene.String(required=False)
    name = graphene.String(required=True, max_length=50)
    alt_language = graphene.String(required=False, max_length=50)
    is_system = graphene.Boolean(required=True)
    is_blocked = graphene.Boolean(required=True)
    # field to save all chosen rights to the role, granted globally (RoleRight.uba = False)
    rights_id = graphene.List(graphene.Int, required=False)
    # the rights granted only on the business objects the user is linked to through a
    # UserBusinessAccess row (RoleRight.uba = True)
    uba_rights_id = graphene.List(graphene.Int, required=False)

    system_role_id = graphene.Int(required=False)


def distinct_rights(rights_id):
    """Drop the duplicates of a right bag sent by the client (order kept)."""
    return None if rights_id is None else list(dict.fromkeys(rights_id))


def update_role_rights_bag(role, rights_id, uba, now):
    """
    Reset one of the two right bags of a role: `uba=False` is the global bag,
    `uba=True` the one only granted on the business objects the user is linked to.
    `rights_id` None means "leave that bag alone".
    """
    if rights_id is None:
        return
    RoleRight.objects.filter(
        role_id=role.id, uba=uba, validity_to__isnull=True).update(validity_to=now)
    for right_id in rights_id:
        # only a row closed by this very call is reopened, so older history is left alone
        role_right = RoleRight.objects.filter(
            role_id=role.id, right_id=right_id, uba=uba, validity_to=now).first()
        if role_right is None:
            RoleRight.objects.create(
                role_id=role.id,
                right_id=right_id,
                uba=uba,
                audit_user_id=role.audit_user_id,
                validity_from=now,
            )
        else:
            role_right.validity_to = None
            role_right.save()


def update_or_create_role(data, user):
    client_mutation_id = data.get("client_mutation_id", None)
    # client_mutation_label = data.get("client_mutation_label", None)

    if "client_mutation_id" in data:
        data.pop("client_mutation_id")
    if "client_mutation_label" in data:
        data.pop("client_mutation_label")
    role_uuid = data.pop("uuid") if "uuid" in data else None
    rights_id = distinct_rights(data.pop("rights_id", None))
    uba_rights_id = distinct_rights(data.pop("uba_rights_id", None))
    if role_uuid:
        role = Role.objects.get(*Role.filter_validity(), uuid=role_uuid)
        role.save_history()
        [setattr(role, k, v) for k, v in data.items()]
        role.save()
        if rights_id is not None or uba_rights_id is not None:
            import datetime

            now = datetime.datetime.now()
            # each bag is reset independently: a client that only sends rights_id
            # leaves the UBA bag untouched
            update_role_rights_bag(role, rights_id, uba=False, now=now)
            update_role_rights_bag(role, uba_rights_id, uba=True, now=now)
            # the rights above were expired with a queryset update, which fires
            # no signal: invalidate once the new set is in place
            invalidate_role_rights(role.id)
    else:
        role = Role.objects.create(**data)
        # create role rights for that role if they were passed to mutation
        for uba, bag in ((False, rights_id), (True, uba_rights_id)):
            if not bag:
                continue
            [
                RoleRight.objects.create(
                    **{
                        "role_id": role.id,
                        "right_id": right_id,
                        "uba": uba,
                        "audit_user_id": role.audit_user_id,
                        "validity_from": data["validity_from"],
                    }
                )
                for right_id in bag
            ]
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            RoleMutation.object_mutated(
                user, role=role, client_mutation_id=client_mutation_id
            )
        return role
    return role


def duplicate_role(data, user):
    client_mutation_id = data.get("client_mutation_id", None)
    # client_mutation_label = data.get("client_mutation_label", None)

    if "client_mutation_id" in data:
        data.pop("client_mutation_id")
    if "client_mutation_label" in data:
        data.pop("client_mutation_label")
    role_uuid = data.pop("uuid") if "uuid" in data else None
    rights_id = distinct_rights(data.pop("rights_id", None))
    uba_rights_id = distinct_rights(data.pop("uba_rights_id", None))
    # get the current Role object to be duplicated
    role = Role.objects.get(*Role.filter_validity(), uuid=role_uuid)
    # copy Role to be dupliacated
    import datetime

    now = datetime.datetime.now()
    duplicated_role = copy(role)
    duplicated_role.id = None
    duplicated_role.uuid = uuid.uuid4()
    duplicated_role.validity_from = now
    [setattr(duplicated_role, k, v) for k, v in data.items()]
    duplicated_role.save()
    for uba, bag in ((False, rights_id), (True, uba_rights_id)):
        if bag:
            # the bag passed to the mutation replaces the duplicated role's one
            role_rights_currently_assigned = RoleRight.objects.filter(
                role_id=role.id, uba=uba, validity_to__isnull=True
            ).values_list("right_id", flat=True)
            for right_id in bag:
                validity_from = now
                if right_id in role_rights_currently_assigned:
                    # role right exist - we can assign validity_from from old entity
                    validity_from = role.validity_from
                # create role right for duplicate role
                RoleRight.objects.create(
                    **{
                        "role_id": duplicated_role.id,
                        "right_id": right_id,
                        "uba": uba,
                        "audit_user_id": duplicated_role.audit_user_id,
                        "validity_from": validity_from,
                    }
                )
        else:
            # nothing passed for that bag, copy it from the duplicated role
            [
                RoleRight.objects.create(
                    **{
                        "role_id": duplicated_role.id,
                        "right_id": role_right.right_id,
                        "uba": uba,
                        "audit_user_id": duplicated_role.audit_user_id,
                        "validity_from": now,
                    }
                )
                for role_right in RoleRight.objects.filter(
                    role_id=role.id, uba=uba, validity_to__isnull=True
                )
            ]

    if client_mutation_id:
        wait_for_mutation(client_mutation_id)
        RoleMutation.object_mutated(
            user, role=duplicated_role, client_mutation_id=client_mutation_id
        )

    return duplicated_role


class CreateRoleMutation(OpenIMISMutation):
    """
    Create a new role, with its chosen role right
    """

    _mutation_module = "core"
    _mutation_class = "CreateRoleMutation"

    class Input(RoleBase, OpenIMISMutation.Input):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            if not user.has_perms(CoreConfig.gql_mutation_create_roles_perms):
                raise PermissionDenied(_("unauthorized"))
            if check_role_unique_name(data.get("name", None)):
                raise ValidationError(_("mutation.duplicate_of_role_name"))
            from core.utils import TimeUtils

            data["validity_from"] = TimeUtils.now()
            data["audit_user_id"] = user.id_for_audit
            update_or_create_role(data, user)
            return None
        except Exception as exc:
            return [
                {"message": "core.mutation.failed_to_create_role", "detail": str(exc)}
            ]


class UpdateRoleMutation(OpenIMISMutation):
    """
    Update a chosen role, with its chosen role right
    """

    _mutation_module = "core"
    _mutation_class = "UpdateRoleMutation"

    class Input(RoleBase, OpenIMISMutation.Input):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            if not user.has_perms(CoreConfig.gql_mutation_update_roles_perms):
                raise PermissionDenied("unauthorized")
            if "uuid" not in data:
                raise ValidationError("There is no uuid in updateMutation input!")
            if check_role_unique_name(data.get("name", None), data["uuid"]):
                raise ValidationError("mutation.duplicate_of_role_name")
            update_or_create_role(data, user)
            return None
        except Exception as exc:
            return [
                {"message": "core.mutation.failed_to_update_role", "detail": str(exc)}
            ]


def set_role_deleted(role):
    try:
        role.delete_history()
        return []
    except Exception as exc:
        logger.debug(exc)
        return {
            "title": role.uuid,
            "list": [
                {
                    "message": "role.mutation.failed_to_change_status_of_role"  # noqa: F504
                    % {"role": str(role)},
                    "detail": role.uuid,
                }
            ],
        }


class DeleteRoleMutation(OpenIMISMutation):
    """
    Delete a chosen role
    """

    _mutation_module = "core"
    _mutation_class = "DeleteRoleMutation"

    class Input(OpenIMISMutation.Input):
        uuids = graphene.List(graphene.String)

    @classmethod
    def async_mutate(cls, user, **data):
        if not user.has_perms(CoreConfig.gql_mutation_delete_roles_perms):
            raise PermissionDenied("unauthorized")
        errors = []
        for role_uuid in data["uuids"]:
            role = Role.objects.filter(uuid=role_uuid).first()
            if role is None:
                errors.append(
                    {
                        "title": role,
                        "list": [
                            {
                                "message": "role.validation.id_does_not_exist"  # noqa: F504
                                % {"id": role_uuid}
                            }
                        ],
                    }
                )
                continue
            errors += set_role_deleted(role)
        if len(errors) == 1:
            errors = errors[0]["list"]
        return errors


class DuplicateRoleMutation(OpenIMISMutation):
    """
    Duplicate a chosen role
    """

    _mutation_module = "core"
    _mutation_class = "DuplicateRoleMutation"

    class Input(OpenIMISMutation.Input):
        uuid = graphene.String(required=True)
        name = graphene.String(required=True, max_length=50)
        alt_language = graphene.String(required=False, max_length=50)
        is_system = graphene.Boolean(required=True)
        is_blocked = graphene.Boolean(required=True)
        # field to save all chosen rights to the role, granted globally (RoleRight.uba = False)
        rights_id = graphene.List(graphene.Int, required=False)
        # rights granted only through a UserBusinessAccess link (RoleRight.uba = True)
        uba_rights_id = graphene.List(graphene.Int, required=False)

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            if not user.has_perms(CoreConfig.gql_mutation_duplicate_roles_perms):
                raise PermissionDenied("unauthorized")
            data["audit_user_id"] = user.id_for_audit
            duplicate_role(data, user)
            return None
        except Exception as exc:
            return [
                {
                    "message": "core.mutation.failed_to_duplicate_role",
                    "detail": str(exc),
                }
            ]


def _uba_day_start(value):
    """A `dateValidFrom` date as the first instant of that day."""
    if value is None or isinstance(value, py_datetime):
        return value
    return py_datetime.combine(value, py_datetime.min.time())


def _uba_day_end(value):
    """A `dateValidTo` date as the last instant of that day: the end date is inclusive."""
    if value is None or isinstance(value, py_datetime):
        return value
    return py_datetime.combine(value, py_datetime.max.time())


class UserBusinessAccessBase:
    link_type = graphene.String(
        description="Code of a UBA link type registered for business_object_model "
                    "(see the ubaLinkTypes query)")
    business_object_model = graphene.String(
        description="'<app_label>.<model>' of the linked object, e.g. location.healthfacility")
    object_id = graphene.String(description="Primary key or uuid of the linked object")
    date_valid_from = graphene.Date(required=False, description="Default: today")
    date_valid_to = graphene.Date(
        required=False, description="Last day the link is valid, inclusive. Default: none")
    active = graphene.Boolean(required=False)


class CreateUserBusinessAccessMutation(OpenIMISMutation):
    """
    Link a user to a business object under a credential (UBA). Needs the UBA create right.
    """

    _mutation_module = "core"
    _mutation_class = "CreateUserBusinessAccessMutation"

    class Input(UserBusinessAccessBase, OpenIMISMutation.Input):
        user_id = graphene.String(
            required=True, description="id of the core user (or uuid of its interactive user)")
        link_type = graphene.String(required=True)
        business_object_model = graphene.String(required=True)
        object_id = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from core.services.uba_services import create_user_business_access

        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            if not user.has_perms(CoreConfig.gql_mutation_create_user_business_access_perms):
                raise PermissionDenied(_("unauthorized"))
            data["date_valid_from"] = _uba_day_start(data.get("date_valid_from"))
            data["date_valid_to"] = _uba_day_end(data.get("date_valid_to"))
            create_user_business_access(data, user)
            return None
        except Exception as exc:
            return [{
                "message": "core.mutation.failed_to_create_user_business_access",
                "detail": str(exc),
            }]


class UpdateUserBusinessAccessMutation(OpenIMISMutation):
    """
    Change a UBA link: its credential, object, validity window or active flag; fields not
    sent are left as they are. Needs the UBA update right.
    """

    _mutation_module = "core"
    _mutation_class = "UpdateUserBusinessAccessMutation"

    class Input(UserBusinessAccessBase, OpenIMISMutation.Input):
        uuid = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from core.services.uba_services import update_user_business_access

        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            if not user.has_perms(CoreConfig.gql_mutation_update_user_business_access_perms):
                raise PermissionDenied(_("unauthorized"))
            if "date_valid_from" in data:
                data["date_valid_from"] = _uba_day_start(data["date_valid_from"])
            if "date_valid_to" in data:
                data["date_valid_to"] = _uba_day_end(data["date_valid_to"])
            update_user_business_access(data, user)
            return None
        except Exception as exc:
            return [{
                "message": "core.mutation.failed_to_update_user_business_access",
                "detail": str(exc),
            }]


class DeleteUserBusinessAccessMutation(OpenIMISMutation):
    """
    Deactivate UBA links (soft delete, the history is kept). Needs the UBA delete right.
    """

    _mutation_module = "core"
    _mutation_class = "DeleteUserBusinessAccessMutation"

    class Input(OpenIMISMutation.Input):
        uuids = graphene.List(graphene.String, required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from core.services.uba_services import delete_user_business_accesses

        if type(user) is AnonymousUser or not user.id:
            raise PermissionDenied(_("mutation.authentication_required"))
        if not user.has_perms(CoreConfig.gql_mutation_delete_user_business_access_perms):
            raise PermissionDenied(_("unauthorized"))
        failures = delete_user_business_accesses(data.get("uuids") or [], user)
        return [
            {
                "message": "core.mutation.failed_to_delete_user_business_access",
                "detail": f"{uuid}: {detail}",
            }
            for uuid, detail in failures
        ] or None


class UserBase:
    uuid = graphene.String(
        required=False,
        read_only=True,
        description="UUID of the core User, one can leave this blank and specify the username instead",
    )
    user_id = graphene.String(required=False)
    other_names = graphene.String(required=True, max_length=50)
    last_name = graphene.String(required=True, max_length=50)
    username = graphene.String(required=True, max_length=8)
    phone = graphene.String(required=False)
    email = graphene.String(required=False)
    password = graphene.String(required=False)
    health_facility_id = graphene.Int(required=False)
    districts = graphene.List(graphene.Int, required=False)
    language = graphene.String(required=True, description="Language code for the user")
    # Interactive User only
    roles = graphene.List(
        graphene.Int,
        required=False,
        description="List of role_ids, required for interactive users",
    )
    default_rows_per_page = graphene.Int(required=False)
    is_superuser = graphene.Boolean(
        required=False,
        description="Grants full access, bypassing rights checks. Only a superuser may "
        "set or clear this flag. Omit to leave it unchanged.",
    )

    # Enrolment Officer / Feedback / Claim Admin specific
    birth_date = graphene.Date(required=False)
    address = graphene.String(required=False)  # multi-line
    works_to = graphene.DateTime(required=False)
    substitution_officer_id = graphene.Int(required=False)
    # TODO VEO_code, last_name, other names, dob, phone
    phone_communication = graphene.Boolean(required=False)
    location_id = graphene.Int(
        required=False, description="Location for the Enrolment Officer"
    )
    village_ids = graphene.List(graphene.Int, required=False)

    user_types = graphene.List(UserTypeEnum, required=True)


class CreateUserMutation(OpenIMISMutation):
    """
    Create a new user, the "core" one but also Interactive, Technical, Officer or Admin
    """

    _mutation_module = "core"
    _mutation_class = "CreateUserMutation"

    class Input(UserBase, OpenIMISMutation.Input):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            if User.objects.filter(
                username=data["username"], *User.filter_validity()
            ).exists():
                raise ValidationError("User with this user name already exists.")
            if not user.has_perms(CoreConfig.gql_mutation_create_users_perms):
                raise PermissionDenied("unauthorized")
            update_or_create_user(data, user)
            return None
        except ValidationError as ve:
            logger.error(f"Validation error: {ve}")
            return [{"message": "core.mutation.validation_error", "detail": str(ve)}]
        except Exception as exc:
            return [
                {"message": "core.mutation.failed_to_create_user", "detail": str(exc)}
            ]


class UpdateUserMutation(OpenIMISMutation):
    """
    Update an existing User and sub-user types
    """

    _mutation_module = "core"
    _mutation_class = "UpdateUserMutation"

    class Input(UserBase, OpenIMISMutation.Input):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            if not user.has_perms(CoreConfig.gql_mutation_update_users_perms):
                raise PermissionDenied("unauthorized")
            update_or_create_user(data, user)

            return None
        except Exception as exc:
            return [
                {"message": "core.mutation.failed_to_update_user", "detail": str(exc)}
            ]


class DeleteUserMutation(OpenIMISMutation):
    """
    Delete a chosen user
    """

    _mutation_module = "core"
    _mutation_class = "DeleteUserMutation"

    class Input(OpenIMISMutation.Input):
        uuids = graphene.List(graphene.String)

    @staticmethod
    def _refusal(target_id, message):
        return {"title": str(target_id), "list": [{"message": message}]}

    @classmethod
    def _refuse_deletion(cls, actor, target):
        """Why `actor` may not delete `target`, or None if it may.

        Deleting a user used to write nothing, so nothing had to stand in the
        way of it. OP-3175 put the Delete action back in the Users searcher and
        OP-3194 made it write, which leaves these two the only thing between an
        administrator and locking the instance out of itself (OP-1572).
        """
        if actor.id == target.id:
            # Signing yourself out of existence mid-request, and never what
            # anyone means by a bulk delete.
            return cls._refusal(target.id, "user.validation.cannot_delete_self")

        if target.is_superuser and not cls._another_superuser_remains(target):
            return cls._refusal(
                target.id, "user.validation.cannot_delete_last_superuser"
            )
        return None

    @staticmethod
    def _another_superuser_remains(target):
        """Is there a superuser other than `target` who is not already deleted?

        Deletion is recorded on the components, not on `core_User` - which is
        why this repeats the clause `resolve_users` uses rather than asking
        `User` directly. Technical users count: they are kept out of the Users
        searcher but can still administer the instance.
        """
        return (
            User.objects.filter(
                Q(i_user__isnull=True)
                | Q(*InteractiveUser.filter_validity(prefix="i_user__")),
                is_superuser=True,
            )
            .exclude(id=target.id)
            .exists()
        )

    @classmethod
    def async_mutate(cls, user, **data):
        if not user.has_perms(CoreConfig.gql_mutation_delete_users_perms):
            raise PermissionDenied("unauthorized")
        errors = []
        # `user` is the caller and stays that way. The loop used to rebind it
        # to each target, which lost the caller's identity after the first one
        # and put a User object in the "title" of the not-found error.
        for user_uuid in data["uuids"]:
            target = User.objects.filter(id=user_uuid).first()
            if target is None:
                errors.append(
                    cls._refusal(
                        user_uuid,
                        "user.validation.id_does_not_exist"  # noqa: F504
                        % {"id": user_uuid},
                    )
                )
                continue
            refusal = cls._refuse_deletion(user, target)
            if refusal:
                errors.append(refusal)
                continue
            failure = set_user_deleted(target)
            if failure:
                # `errors += failure` appended the dict's *keys*, so every
                # failure reached the journal as ["title", "list"] (OP-3195).
                errors.append(failure)
        if len(errors) == 1:
            errors = errors[0]["list"]
        return errors


class ChangeUserLanguageMutation(OpenIMISMutation):
    """
    Update an existing User Language and do not change history data
    """

    _mutation_module = "core"
    _mutation_class = "ChangeUserLanguageMutation"

    class Input(OpenIMISMutation.Input):
        language_id = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            data["audit_user_id"] = user.id_for_audit
            change_user_language(user, language_id=data["language_id"])

            return None
        except Exception as exc:
            return [
                {
                    "message": "core.mutation.failed_to_update_user_language",
                    "detail": str(exc),
                }
            ]


class ChangeUserDefaultRowsPerPageMutation(OpenIMISMutation):
    """
    Update default rows per page for the currently authenticated user.
    """

    _mutation_module = "core"
    _mutation_class = "ChangeUserDefaultRowsPerPageMutation"

    class Input(OpenIMISMutation.Input):
        default_rows_per_page = graphene.Int(required=False)

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            change_user_default_rows_per_page(user, data.get("default_rows_per_page"))
            return None
        except Exception as exc:
            return [
                {
                    "message": "core.mutation.failed_to_update_default_rows_per_page",
                    "detail": str(exc),
                }
            ]


@transaction.atomic
@validate_payload_for_obligatory_fields(CoreConfig.fields_controls_user, "data")
def update_or_create_user(data, user):
    client_mutation_id = data.get("client_mutation_id", None)
    # client_mutation_label = data.get("client_mutation_label", None)
    user_uuid = data.pop("uuid", None)
    incoming_email = data.get("email")
    is_superuser = data.pop("is_superuser", None)
    # The superuser flag grants every right, hence the ability to escalate any
    # other user: only a superuser may hand it out.
    if is_superuser is not None and not user.is_superuser:
        raise PermissionDenied(_("mutation.user_is_superuser_not_grantable"))
    if user_uuid:
        is_self = uuid.UUID(str(user_uuid)) == uuid.UUID(str(user.id))
        # Self-demotion is guarded on the flag alone. There used to be a second
        # guard here, refusing the save when the incoming roles held none whose
        # IsSystem was 64: it was written when that legacy label still conferred
        # admin. It no longer does, so the guard protected nothing and only
        # forced an administrator to keep a role they may not want.
        if is_self and is_superuser is False:
            raise ValidationError(_("mutation.user_cannot_demote_self"))
        current_user = InteractiveUser.objects.filter(user__id=user_uuid).first()

        current_email = current_user.email if current_user else None

        if incoming_email:
            if not check_email_validity(incoming_email):
                raise ValidationError(_("mutation.user_email_invalid"))
            if current_email != incoming_email:
                if check_user_unique_email(user_email=data["email"]):
                    raise ValidationError(_("mutation.user_email_duplicated"))
        else:
            raise ValidationError(_("mutation.user_no_email_provided"))

    username = data.get("username")

    if len(username) > CoreConfig.username_code_length:
        raise ValidationError(_("mutation.user_username_too_long"))

    if not CoreConfig.username_changeable and current_user.username != username:
        raise ValidationError(_("mutation.user_username_not_changeable"))

    if "client_mutation_id" in data:
        data.pop("client_mutation_id")
    if "client_mutation_label" in data:
        data.pop("client_mutation_label")

    if "default_rows_per_page" in data:
        validate_default_rows_per_page(data["default_rows_per_page"])

    if UT_INTERACTIVE in data["user_types"]:
        i_user, i_user_created = create_or_update_interactive_user(
            user_uuid, data, user, len(data["user_types"]) > 1
        )
    else:
        i_user = None
    if UT_OFFICER in data["user_types"]:
        health_facility_id = data.get("health_facility_id", None)
        eo_data = data.copy()
        eo_data["code"] = data.get('username', data.get('login_name', None))
        if health_facility_id:
            try:
                HealthFacility = apps.get_model("location", "HealthFacility")
                hf = HealthFacility.objects.filter(id=health_facility_id).first()
                if hf:
                    officer_location_id = hf.location
                    eo_data["location_id"] = officer_location_id.id
            except Exception as e:
                logger.warning("Error %s ", str(e))
        officer, officer_created = create_or_update_officer(
            user_uuid,
            eo_data,
            user.id_for_audit,
            UT_INTERACTIVE in data["user_types"],
        )
    else:
        officer = None
    if UT_CLAIM_ADMIN in data["user_types"]:
        ca_data = data.copy()
        ca_data["code"] = data.get('username', data.get('login_name', None))
        claim_admin, claim_admin_created = create_or_update_claim_admin(
            user_uuid, ca_data, user.id_for_audit, UT_INTERACTIVE in data["user_types"]
        )
    else:
        claim_admin = None
    core_user, core_user_created = create_or_update_core_user(
        user_uuid=user_uuid,
        username=username,
        i_user=i_user,
        officer=officer,
        claim_admin=claim_admin,
        silent=True,
        is_superuser=is_superuser,
    )

    if client_mutation_id:
        wait_for_mutation(client_mutation_id)
        UserMutation.object_mutated(
            user, core_user=core_user, client_mutation_id=client_mutation_id
        )
    return core_user


def check_email_validity(email):
    # checks if string is a valid email address
    # using regex provided in the HTML5 standard
    # it omits some RFC recommendations by design
    # https://html.spec.whatwg.org/multipage/input.html#valid-e-mail-address
    import re

    regex = re.compile(
        r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9]"
        r"(?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
    )
    if not re.fullmatch(regex, email):
        return False
    return True


def set_user_deleted(user):
    try:
        with transaction.atomic():
            if user.i_user_id:
                InteractiveUser.locked_from_database(user.i_user_id).delete_history()
            if user.t_user_id:
                TechnicalUser.objects.select_for_update().get(pk=user.t_user_id).delete_history()
            if user.officer:
                user.officer.delete_history()
            if user.claim_admin:
                user.claim_admin.delete_history()
            user.delete_history()
            revocation.revoke(user.pk)
        return []
    except Exception as exc:
        logger.debug(exc)
        logger.info(
            "role.mutation.failed_to_change_status_of_user" % {"user": str(user)}  # noqa: F504
        )
        return {
            "title": user.id,
            "list": [
                {
                    "message": "role.mutation.failed_to_change_status_of_user"  # noqa: F504
                    % {"user": str(user)},
                    "detail": user.id,
                }
            ],
        }


def change_user_language(user, language_id):
    try:
        updated_user = InteractiveUser.objects.filter(
            user__id=user.id, *InteractiveUser.filter_validity()
        ).first()
        updated_user.language_id = language_id
        updated_user.save(user=user)
    except Exception as exc:
        logger.error(
            "[OpenIMISMutation] Failed to change user language for user %s: %s",
            user.id,
            str(exc),
        )
        raise


def change_user_default_rows_per_page(user, default_rows_per_page):
    updated_user = InteractiveUser.objects.filter(
        user__id=user.id, *InteractiveUser.filter_validity()
    ).first()
    if not updated_user:
        raise ValidationError("No interactive user found")

    validate_default_rows_per_page(default_rows_per_page)
    json_ext = updated_user.json_ext if isinstance(updated_user.json_ext, dict) else {}
    json_ext[DEFAULT_ROWS_PER_PAGE_JSON_EXT_KEY] = default_rows_per_page
    updated_user.json_ext = json_ext

    updated_user.save(user=user)


class ChangePasswordMutation(graphene.relay.ClientIDMutation):
    """
    Change a user's password. Either the user can update his own by providing the old password, or an administrator
    (actually someone with the rights to update users) can force it for anyone without providing the old password.
    """

    class Input:
        username = graphene.String(
            required=False,
            description="By default, this operation works on the logged user,"
            "only administrators can run it on any user",
        )
        old_password = graphene.String(
            required=False,
            description="Mandatory to change the current user password, administrators can leave this blank",
        )
        new_password = graphene.String(required=True, description="New password to set")

    success = graphene.Boolean()
    error = graphene.String()

    @classmethod
    def mutate_and_get_payload(
        cls, root, info, new_password, old_password=None, username=None, **input
    ):
        try:
            user = info.context.user
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            change_user_password(
                user,
                username_to_update=username,
                old_password=old_password if not username else None,
                new_password=new_password,
            )
            return ChangePasswordMutation(success=True)
        except Exception as exc:
            logger.exception(exc)
            return ChangePasswordMutation(
                success=False,
                error=gettext_lazy("Failed to change user password"),
            )


class SignOutEverywhereMutation(graphene.relay.ClientIDMutation):
    """End every outstanding session for a user. Either the user does it to
    themselves, or someone with the rights to update users does it for anyone.
    """

    class Input:
        username = graphene.String(
            required=False,
            description="By default this operation works on the logged user; "
            "only administrators can run it on any user",
        )

    success = graphene.Boolean()
    error = graphene.String()

    @classmethod
    def mutate_and_get_payload(cls, root, info, username=None, **input):
        try:
            user = info.context.user
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            sign_out_everywhere(user, username_to_sign_out=username)
            return SignOutEverywhereMutation(success=True)
        except Exception as exc:
            logger.exception(exc)
            return SignOutEverywhereMutation(
                success=False,
                error=gettext_lazy("Failed to sign the user out everywhere"),
            )


class ResetUserSecondFactorMutation(OpenIMISMutation):
    """Remove every second-factor device a user has and end their sessions.

    An OpenIMISMutation because this one has to leave a record: the base class
    writes a mutation log for authenticated attempts, including permission
    refusals. The class name carries
    "User" and the input is named uuid because that pair is what links the row
    to the account it was about.
    """

    _mutation_module = "core"
    _mutation_class = "ResetUserSecondFactorMutation"

    class Input(OpenIMISMutation.Input):
        uuid = graphene.String(
            required=True, description="The user whose second factor is reset"
        )

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            if type(user) is AnonymousUser or not user.id:
                raise PermissionDenied(_("mutation.authentication_required"))
            recovery.reset_second_factor(user, data["uuid"])
            return None
        except Exception as exc:
            return [
                {
                    "message": "core.mutation.failed_to_reset_second_factor",
                    "detail": str(exc),
                }
            ]


class IssueRecoveryCodesMutation(graphene.relay.ClientIDMutation):
    """Hand the signed-in user a fresh set of recovery codes, once.

    Deliberately not an OpenIMISMutation: that base returns only the id of a
    log row, and these codes have to reach the client - while the log row
    keeps the mutation's input and result, which is the last place a spare
    set of credentials should be written. A current code is the price, so a
    stolen session cannot mint its own way around the factor it got past.
    """

    class Input:
        otp = graphene.String(
            required=True, description="A current code from any confirmed device"
        )
        otp_device = graphene.String(
            required=False,
            description="A device persistent_id to try instead of all of them",
        )

    codes = graphene.List(graphene.String)
    success = graphene.Boolean()
    error = graphene.String()
    locked_until = graphene.String()

    @classmethod
    def mutate_and_get_payload(cls, root, info, otp, otp_device=None, **input):
        user = info.context.user
        if type(user) is AnonymousUser or not user.id:
            raise PermissionDenied(_("mutation.authentication_required"))
        try:
            codes = recovery.reissue_recovery_codes(user, otp, otp_device)
            return IssueRecoveryCodesMutation(success=True, codes=codes)
        except SecondFactorError as exc:
            # lockedUntil rides along when the devices are backing off, the
            # way tokenAuth reports it, so a client knows to wait rather than
            # reading a back-off as a wrong code.
            return IssueRecoveryCodesMutation(
                success=False,
                error=exc.code,
                locked_until=exc.extensions.get("lockedUntil"),
            )
        except Exception as exc:
            logger.exception(exc)
            return IssueRecoveryCodesMutation(
                success=False, error=gettext_lazy("Failed to issue recovery codes")
            )


class ResetPasswordMutation(graphene.relay.ClientIDMutation):
    """
    Recover a user' account using its username or e-mail address.
    """

    class Input:
        username = graphene.String(
            required=True,
            description=gettext_lazy("Username of the account to recover"),
        )

    success = graphene.Boolean()
    error = graphene.String()

    @classmethod
    def mutate_and_get_payload(cls, root, info, username, **input):
        try:
            reset_user_password(info.context, username)
            return ResetPasswordMutation(success=True)
        except Exception as exc:
            logger.exception(exc)
            return ResetPasswordMutation(
                success=False,
                error=gettext_lazy("Failed to reset password."),
            )


class SetPasswordMutation(graphene.relay.ClientIDMutation):
    """
    Set a password using a pre-generated token received by email
    """

    class Input:
        username = graphene.String(
            required=True, description=gettext_lazy("Username of the user")
        )
        token = graphene.String(
            required=True, description=gettext_lazy("Token used to validate the user")
        )
        new_password = graphene.String(
            required=True, description=gettext_lazy("New password for the user")
        )

    success = graphene.Boolean()
    error = graphene.String()

    @classmethod
    def mutate_and_get_payload(cls, root, info, username, token, new_password, **input):
        request = info.context
        log_reset_password_attempt(request, username)
        try:
            check_lockout(request)
            set_user_password(info.context, username, token, new_password)
            return SetPasswordMutation(success=True)
        except GraphQLError as gql_error:
            logger.exception(gql_error)
            return SetPasswordMutation(
                success=False,
                error=gql_error.message,
            )
        except Exception as exc:
            logger.exception(exc)
            return SetPasswordMutation(
                success=False,
                error=gettext_lazy("Failed to set password."),
            )


class OpenimisObtainJSONWebToken(mixins.ResolveMixin, JSONWebTokenMutation):
    """Obtain JSON Web Token mutation, with auto-provisioning from tblUsers"""

    class Arguments:
        # Both optional. A client that knows nothing about a second factor
        # sends neither; one refused with SECOND_FACTOR_REQUIRED resubmits
        # the same call with otp. otp_device names the device a code was sent
        # to, for channels that send one first; unset means any device.
        otp = graphene.String(
            description=gettext_lazy("Second-factor code from any confirmed device")
        )
        otp_device = graphene.String(
            description=gettext_lazy(
                "Device the code is for (a persistent id); unset tries all of them"
            )
        )

    @classmethod
    def mutate(cls, root, info, **kwargs):

        username = kwargs.get("username")
        password = kwargs.get("password")
        request = info.context

        check_lockout(request)
        # Password and second factor both pass in here, ahead of the token
        # super().mutate mints and of the session opened below.
        info.context.user = authenticate_login(
            request,
            username,
            password,
            otp=kwargs.get("otp"),
            otp_device=kwargs.get("otp_device"),
        )
        result = super().mutate(cls, info, **kwargs)
        if jwt_settings.JWT_LONG_RUNNING_REFRESH_TOKEN:
            revocation.bind_saved_refresh(result)
        open_admin_session(request, info.context.user)
        return result


class OpenimisRefresh(graphql_jwt.mutations.Refresh):
    @classmethod
    def mutate(cls, root, info, **kwargs):
        if jwt_settings.JWT_LONG_RUNNING_REFRESH_TOKEN:
            return cls.refresh_saved_token(root, info, **kwargs)
        with revocation.refresh_context(info.context):
            return super().mutate(root, info, **kwargs)

    @classmethod
    @ensure_refresh_token
    @transaction.atomic
    def refresh_saved_token(cls, root, info, refresh_token, **kwargs):
        context = info.context
        saved_token = get_refresh_token(refresh_token, context)
        # Serialize rotation with revocation. The parent reloads the token
        # after the lock, so a token just revoked cannot issue a replacement.
        revocation.lock_user(saved_token.user_id)
        session, issued_at = revocation.saved_refresh_login(refresh_token, saved_token)
        try:
            revocation.assert_saved_refresh_current(saved_token.user, issued_at, session)
        except InvalidTokenError as exc:
            raise jwt_exceptions.JSONWebTokenError(_("Invalid token")) from exc
        with revocation.refresh_context(context, issued_at, session):
            result = super().mutate(root, info, refresh_token=refresh_token, **kwargs)
            revocation.bind_saved_refresh(result)
            return result


class GetCsrfTokenMutation(graphene.Mutation):
    csrf_token = graphene.String()

    @classmethod
    @login_required
    def mutate(cls, root, info):
        csrf_token = get_token(info.context)
        if not csrf_token:
            raise CodedGraphQLError("CSRF token could not be generated")
        if info.context and hasattr(info.context, 'session'):
            info.context.session['csrftoken'] = csrf_token
            info.context.session.save()
        return GetCsrfTokenMutation(csrf_token=csrf_token)


class LogoutMutation(graphene.Mutation):
    """Terminate the caller's session server side, not just in their browser.

    deleteTokenCookie/deleteRefreshTokenCookie only ask the browser to drop the
    cookies: neither of them touches any server-side state. Two things therefore
    used to outlive a logout:

      * the Django session. user_authentication() calls django login() for staff
        users, so an admin gets a sessionid whose session record is never
        destroyed. SessionAuthentication is one of the DRF default authentication
        classes, so that cookie alone still authenticates /core/users/current_user/
        and the front end silently logged the admin back in on the next page load.
      * a long-running refresh token, when JWT_LONG_RUNNING_REFRESH_TOKEN is on:
        it lives in the database and stays usable until it expires.

    Listed in JWT_ALLOW_ANY_CLASSES so that logging out still works once the
    access token has expired - that is precisely when the front end needs it.
    """

    success = graphene.Boolean(required=True)

    @classmethod
    def mutate(cls, root, info):
        request = info.context

        success = True
        try:
            cls._revoke_access_token(request)
            cls._revoke_refresh_token(request)
        except DatabaseError:
            logger.exception("Could not revoke credentials on logout")
            success = False
        finally:
            cls._flush_django_session(request)
            cls._delete_auth_cookies(request)
            cls._forget_presented_credentials(request)

        return cls(success=success)

    @staticmethod
    def _forget_presented_credentials(request):
        """Stop the rest of this request from authenticating with the revoked token.

        graphql_jwt's middleware authenticates again for every field it
        resolves while the user is anonymous, which django_logout just made
        them. Unless LogoutMutation is in JWT_ALLOW_ANY_CLASSES, resolving
        ``success`` would present the token revoked above and turn a
        successful logout into "Invalid token".
        """
        request.META.pop(jwt_settings.JWT_AUTH_HEADER_NAME, None)
        cookies = getattr(request, "COOKIES", None)
        if isinstance(cookies, dict):
            cookies.pop(jwt_settings.JWT_COOKIE_NAME, None)

    @staticmethod
    def _revoke_access_token(request):
        token = get_credentials(request)
        if not token:
            return
        try:
            payload = get_payload(token)
        except jwt_exceptions.JSONWebTokenError:
            return
        session = revocation.login_id(payload)
        if session is None:
            return
        user_id = User.objects.all().filter(username=payload["username"]).values_list("pk", flat=True).first()
        if user_id is not None:
            revocation.revoke_login(user_id, session, payload["exp"])

    @staticmethod
    @transaction.atomic
    def _revoke_refresh_token(request):
        if not jwt_settings.JWT_LONG_RUNNING_REFRESH_TOKEN:
            return
        token = request.COOKIES.get(jwt_settings.JWT_REFRESH_TOKEN_COOKIE_NAME)
        if not token:
            return
        try:
            saved_token = get_refresh_token(token, request)
        except jwt_exceptions.JSONWebTokenError:
            return
        session, _ = revocation.saved_refresh_login(token, saved_token)
        revocation.revoke_login(saved_token.user_id, session)
        saved_token.revoke(request)

    @staticmethod
    def _flush_django_session(request):
        """Destroy the session record and let SessionMiddleware drop the cookie."""
        if not hasattr(request, "session"):
            return

        try:
            django_logout(request)
        except Exception as exc:
            logger.warning("Could not flush the Django session on logout: %s", exc)

    @staticmethod
    def _delete_auth_cookies(request):
        """Ask the jwt_cookie decorator to emit the cookie-deleting headers.

        It only tests hasattr(), and we set both unconditionally rather than
        mirroring the graphql_jwt mixins, so the deletion headers go out even
        when the browser did not send the cookie back.
        """
        request.delete_jwt_cookie = True
        request.delete_refresh_token_cookie = True


class Mutation(graphene.ObjectType):
    mark_notifications_read = MarkNotificationsRead.Field()
    create_role = CreateRoleMutation.Field()
    update_role = UpdateRoleMutation.Field()
    delete_role = DeleteRoleMutation.Field()
    duplicate_role = DuplicateRoleMutation.Field()

    create_user_business_access = CreateUserBusinessAccessMutation.Field()
    update_user_business_access = UpdateUserBusinessAccessMutation.Field()
    delete_user_business_access = DeleteUserBusinessAccessMutation.Field()

    create_user = CreateUserMutation.Field()
    update_user = UpdateUserMutation.Field()
    delete_user = DeleteUserMutation.Field()
    change_user_language = ChangeUserLanguageMutation.Field()
    change_user_default_rows_per_page = ChangeUserDefaultRowsPerPageMutation.Field()

    change_password = ChangePasswordMutation.Field()
    reset_password = ResetPasswordMutation.Field()
    set_password = SetPasswordMutation.Field()
    sign_out_everywhere = SignOutEverywhereMutation.Field()
    reset_user_second_factor = ResetUserSecondFactorMutation.Field()
    issue_recovery_codes = IssueRecoveryCodesMutation.Field()

    token_auth = OpenimisObtainJSONWebToken.Field()
    verify_token = graphql_jwt.mutations.Verify.Field()
    refresh_token = OpenimisRefresh.Field()
    revoke_token = graphql_jwt.mutations.Revoke.Field()

    # Kept for backward compatibility with older front ends. They only clear the
    # browser cookies; new callers must use `logout`, which also tears down the
    # server-side session.
    delete_token_cookie = graphql_jwt.DeleteJSONWebTokenCookie.Field()
    delete_refresh_token_cookie = graphql_jwt.DeleteRefreshTokenCookie.Field()
    logout = LogoutMutation.Field()
    get_csrf_token = GetCsrfTokenMutation.Field()


def on_role_mutation(sender, **kwargs):
    uuid = kwargs["data"].get("uuid", None)
    if not uuid:
        return []

    # For duplicate log is created in the duplicate_role function, mutation log added here would reference original role
    if (
        "Role" in str(sender._mutation_class)
        and sender._mutation_class != "DuplicateRoleMutation"
    ):
        impacted = Role.objects.get(*Role.filter_validity(), uuid=uuid)
        RoleMutation.objects.create(
            role=impacted, mutation_id=kwargs["mutation_log_id"]
        )

    return []


def _uba_mutation_users(data):
    """The users whose links a UBA mutation writes: its `uuid` is a link's, not a user's."""
    from core.services.uba_services import resolve_core_user

    if data.get("user_id"):
        user = resolve_core_user(data["user_id"])
        return [user] if user else []
    uuids = data.get("uuids") or ([data["uuid"]] if data.get("uuid") else [])
    users = {}
    for link_uuid in uuids:
        try:
            link = UserBusinessAccess.objects.all().filter(uuid=link_uuid).select_related("user").first()
        except (ValidationError, ValueError, TypeError):
            link = None
        if link is not None:
            users[link.user_id] = link.user
    return list(users.values())


def on_user_mutation(sender, **kwargs):
    if "UserBusinessAccess" in str(sender._mutation_class):
        # journalled on the user the links belong to
        for impacted in _uba_mutation_users(kwargs["data"]):
            UserMutation.objects.create(core_user=impacted, mutation_id=kwargs["mutation_log_id"])
        return []
    uuid = kwargs["data"].get("uuid", None)
    if not uuid:
        return []

    # For duplicate log is created in the duplicate_role function, mutation log added here would reference original role
    if "User" in str(sender._mutation_class):
        impacted = User.objects.get(id=uuid)
        UserMutation.objects.create(
            core_user=impacted, mutation_id=kwargs["mutation_log_id"]
        )

    return []


def bind_signals():
    signal_mutation_module_validate["core"].connect(on_role_mutation)
    signal_mutation_module_validate["core"].connect(on_user_mutation)


def log_reset_password_attempt(request, username):
    ip_address = request.axes_ip_address
    user_agent = request.axes_user_agent
    attempt_time = request.axes_attempt_time
    attempt_data = {
        "user_agent": user_agent,
        "ip_address": ip_address,
        "username": username,
        "attempt_time": attempt_time,
        "get_data": request.GET.dict(),
        "post_data": request.POST.dict(),
        "failures_since_start": 1,
        "path_info": request.path,
    }

    try:
        with transaction.atomic():
            AccessAttempt.objects.create(**attempt_data)
    except IntegrityError:
        attempt = AccessAttempt.objects.get(
            user_agent=user_agent, ip_address=ip_address, username=username
        )
        attempt.failures_since_start += 1
        attempt.attempt_time = attempt_time
        attempt.get_data = attempt_data["get_data"]
        attempt.post_data = attempt_data["post_data"]
        attempt.save()


def get_user_attempts(request):
    # django-axes 7 moved get_user_attempts from axes.attempts onto the database handler.
    handler = AxesDatabaseHandler()
    if hasattr(handler, "get_user_attempts"):
        return handler.get_user_attempts(request)
    from axes.attempts import get_user_attempts as legacy_get_user_attempts

    return legacy_get_user_attempts(request)


def check_lockout(request):
    attempts = get_user_attempts(request)
    if attempts:
        from django.db.models import Max

        last_attempt_time = max(
            (
                attempt.aggregate(Max("attempt_time"))["attempt_time__max"]
                for attempt in attempts
                if attempt.exists()
            ),
            default=None,
        )

        if last_attempt_time:
            handler = AxesDatabaseHandler()
            failure_count = handler.get_failures(request)
            if failure_count >= settings.AXES_FAILURE_LIMIT:
                # Calculate the remaining time of the lockout
                remaining_lockout_delta = settings.AXES_COOLOFF_TIME - (
                    now() - last_attempt_time
                )
                remaining_minutes = int(remaining_lockout_delta.total_seconds() / 60)
                raise LockedOut(
                    f"Too many failed attempts."
                    f"Try again in {remaining_minutes} minutes."
                )
