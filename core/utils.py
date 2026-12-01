import ast
import json
import logging
import uuid
from importlib import import_module
from typing import Any, Dict
from collections.abc import Mapping
import core
import graphene
import jsonschema
from django.db import models
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError, FieldDoesNotExist
from core.gql_errors import AuthenticationRequired
from django.core.files.storage import default_storage
from django.db.models import Q, ForeignKey
from django.http import FileResponse
from django.utils.translation import gettext as _
from password_validator import PasswordValidator
from zxcvbn import zxcvbn
import datetime
from core.cache_control import (
    cache_delete,
    cache_delete_many,
    cache_get,
    cache_get_many,
    cache_set,
    cache_set_many,
)
from functools import lru_cache
# utils/request_local.py
import threading
from django.db import transaction
# from simple_history.utils import update_change_reason
from django.db.models import Func, UUIDField
from django.db import connection as db_connection
from uuid6 import uuid7 as uuidv7  # noqa: F401
try:
    from simple_history.models import HistoricalRecords
except Exception:
    HistoricalRecords = None

_request_local = threading.local()

logger = logging.getLogger(__file__)

__all__ = [
    "TimeUtils",
    "full_class_name",
    "comparable",
    "filter_validity",
    "prefix_filterset",
    "assert_string_length",
    "PATIENT_CATEGORY_MASK_MALE",
    "PATIENT_CATEGORY_MASK_FEMALE",
    "PATIENT_CATEGORY_MASK_ADULT",
    "PATIENT_CATEGORY_MASK_MINOR",
    "patient_category_mask",
    "ExtendedConnection",
    "get_scheduler_method_ref",
    "ExtendedRelayConnection",
    "subtract_date_ranges",
    "is_production_mode",
]


def is_production_mode():
    """Whether the instance runs in production ``MODE``, compared case-insensitively.

    The assembly normalises ``MODE`` to lower case -- ``settings.MODE`` is always
    ``'prod'`` or ``'dev'`` (``openIMIS/settings/common.py``:
    ``MODE = os.environ.get("MODE", 'prod').lower()``). Several production-only
    gates historically compared it against the upper-case literal ``"PROD"``,
    which never matched, silently disabling the prod-only security middleware
    (rate limiting and security headers). Normalising here keeps every gate firing
    regardless of the case ``MODE`` is written in. Read at call time so a test may
    override ``settings.MODE``.
    """
    return str(getattr(settings, "MODE", "")).lower() == "prod"


def get_current_user():
    return getattr(_request_local, "user", None)


def set_current_user(user):
    _request_local.user = user


def clear_current_user():
    if hasattr(_request_local, "user"):
        del _request_local.user
    clear_access_cache()


# Request header (in its WSGI META form) carrying the user to impersonate.
IMPERSONATE_USER_META = "HTTP_X_IMPERSONATE_USER"

# Wording matters: the frontend matches this substring to detect a rejected
# impersonation and drop its own impersonation state, so every refusal below
# leads with it.
INVALID_IMPERSONATION_TARGET = "Invalid impersonation target"


class ImpersonationDenied(PermissionDenied):
    """Raised when a request may not impersonate the user it asked for.

    Subclasses PermissionDenied so existing handlers keep treating it as a
    permission failure, but it is distinguishable so that the GraphQL layer can
    surface its message to the client instead of a generic NO_PERMISSION: the
    frontend needs that message to stop impersonating.
    """


def get_original_user():
    """The authenticated user behind an impersonation, None when not impersonating.

    Audit trails record this one rather than the impersonated user, so history
    always attributes a change to whoever actually made it.
    """
    return getattr(_request_local, "original_user", None)


def set_original_user(user):
    _request_local.original_user = user


def clear_original_user():
    if hasattr(_request_local, "original_user"):
        del _request_local.original_user


def _get_thread_access_cache(name):
    cache = getattr(_request_local, name, None)
    if cache is None:
        cache = {}
        setattr(_request_local, name, cache)
    return cache


def is_authentication_checked():
    return getattr(_request_local, "authentication_checked", False)


def set_authentication_checked():
    _request_local.authentication_checked = True


def get_business_access_cache():
    return _get_thread_access_cache("business_access_cache")


def get_content_type_cache():
    return _get_thread_access_cache("content_type_cache")


def get_cache_memo():
    """Stands in for a cache that cannot be trusted across requests (core.cache_control)."""
    return _get_thread_access_cache("cache_memo")


def clear_access_cache():
    for attr in ("authentication_checked", "business_access_cache", "content_type_cache", "cache_memo"):
        if hasattr(_request_local, attr):
            delattr(_request_local, attr)


def clear_authentication_cache():
    clear_access_cache()


def clear_history_context():
    """Clear simple-history request context to avoid stale user references
    across tests/requests that can lead to history_user FK violations
    referencing non-existent (rolled back) User rows.
    """
    if HistoricalRecords is not None:
        try:
            if hasattr(HistoricalRecords, "context") and hasattr(HistoricalRecords.context, "request"):
                del HistoricalRecords.context.request
        except Exception:
            pass
        # Also clear the backwards compat thread local if present
        try:
            if hasattr(HistoricalRecords, "thread") and hasattr(HistoricalRecords.thread, "request"):
                del HistoricalRecords.thread.request
        except Exception:
            pass


def impersonation_target_id(request):
    """Read the impersonation header off a request or a GraphQL context."""
    meta = getattr(request, "META", None)
    if meta is None:
        meta = getattr(getattr(request, "request", None), "META", None)
    return meta.get(IMPERSONATE_USER_META) if meta else None


def handle_impersonation(request, user):
    """Resolve the effective user for a request, honouring X-Impersonate-User.

    Sets the thread-local current user (the effective one) and original user
    (the authenticated one, and only while impersonating), then returns the
    effective user. Every authenticated request goes through this so the thread
    locals get rewritten rather than inherited from whatever ran on the thread
    before, which is what keeps an impersonation from leaking into the next call.

    Impersonation is a dev/support aid gated by CoreConfig.impersonation_enabled
    (.env IMPERSONATION_ENABLED -> settings.IMPERSONATION_ENABLED), so on a
    production instance the header is refused outright.
    """
    target_id = impersonation_target_id(request)
    if not target_id:
        set_original_user(None)
        set_current_user(user)
        return user

    # Lazy import: core.utils is imported from core.models, which loads before
    # core.apps has finished setting up.
    from core.apps import CoreConfig

    if not CoreConfig.impersonation_enabled:
        # Rejected the same way as a bad target so the frontend drops its own
        # impersonation state; the log line is what tells an operator that the
        # feature is merely switched off here.
        logger.warning(
            "Refused impersonation by %s: impersonation is disabled on this instance",
            getattr(user, "username", user),
        )
        raise ImpersonationDenied(
            "%s: impersonation is disabled on this instance"
            % INVALID_IMPERSONATION_TARGET
        )

    if not getattr(user, "is_superuser", False):
        logger.warning(
            "Refused impersonation by non-superuser %s", getattr(user, "username", user)
        )
        raise ImpersonationDenied(
            "%s: impersonation requires superuser privileges"
            % INVALID_IMPERSONATION_TARGET
        )

    from django.apps import apps

    User = apps.get_model("core", "User")
    try:
        # Only interactive users carry the rights an impersonated session needs.
        target_user = User.objects.get(
            id=uuid.UUID(str(target_id)),
            i_user__isnull=False,
            i_user__active=True,
        )
    except (ValueError, TypeError, AttributeError, User.DoesNotExist) as exc:
        logger.warning(
            "Refused impersonation by %s: %r is not a valid target",
            getattr(user, "username", user),
            target_id,
        )
        raise ImpersonationDenied(INVALID_IMPERSONATION_TARGET) from exc

    set_original_user(user)
    set_current_user(target_user)
    logger.info(
        "Superuser %s is impersonating %s", user.username, target_user.username
    )
    return target_user


class TimeUtils(object):

    @classmethod
    def now(cls):
        return core.datetime.datetime.now()

    @classmethod
    def date(cls):
        return core.datetime.datetime.date(cls.now())


def full_class_name(o):
    module = o.__class__.__module__
    if module is None or module == str.__class__.__module__:
        return o.__class__.__name__
    return module + "." + o.__class__.__name__


def comparable(cls):
    """Class decorator providing generic comparison functionality"""

    def __eq__(self, other):
        return isinstance(other, self.__class__) and self.__dict__ == other.__dict__

    def __ne__(self, other):
        return not self.__eq__(other)

    cls.__eq__ = __eq__
    cls.__ne__ = __ne__
    return cls


def filter_validity(arg="validity", prefix="", **kwargs):

    validity = kwargs.get(arg)
    if validity is None:
        return [Q(**{f"{prefix}validity_to__isnull": True})]
    elif isinstance(validity, str):
        validity = datetime.datetime.strptime(validity)
    validity = datetime.datetime(
        validity.year, validity.month, validity.day, 23, 59, 59
    )
    return [
        Q(**{f"{prefix}validity_from__lte": validity}),
        Q(**{f"{prefix}validity_to__isnull": True})
        | Q(**{f"{prefix}validity_to__gte": validity}),
    ]


def filter_validity_business_model(
    arg="dateValidFrom__Gte", arg2="dateValidTo__Lte", **kwargs
):
    date_valid_from = kwargs.get(arg)
    date_valid_to = kwargs.get(arg2)
    # default scenario
    if not date_valid_from and not date_valid_to:
        today = core.datetime.datetime.now()
        return __place_the_filters(date_start=today, date_end=None)

    # scenario - only date valid to set
    if not date_valid_from and date_valid_to:
        today = core.datetime.datetime.now()
        oldest = min([today, date_valid_to])
        return __place_the_filters(date_start=oldest, date_end=date_valid_to)

    # scenario - only date valid from
    if date_valid_from and not date_valid_to:
        return __place_the_filters(date_start=date_valid_from, date_end=None)

    # scenario - both filters set
    if date_valid_from and date_valid_to:
        return __place_the_filters(date_start=date_valid_from, date_end=date_valid_to)


def __place_the_filters(date_start, date_end):
    """funtion related to 'filter_validity_business_model'
    function so as to set up the chosen filters
    to filter the validity of the entity
    """
    if not date_end:
        return (
            Q(date_valid_from__isnull=False),
            Q(date_valid_to__isnull=True) | Q(date_valid_to__gte=date_start),
        )
    return (
        Q(date_valid_from__lte=date_end),
        Q(date_valid_to__isnull=True) | Q(date_valid_to__gte=date_start),
    )


_UNSET = object()


def deleted_filter(model, is_deleted=False):
    """The "is this row deleted" clause, in whichever form `model` records it.

    openIMIS marks deletion two ways, and they are each other's negation:

    - HistoryModel / HistoryBusinessModel: `is_deleted`
    - the legacy OpenIMISModel family:     `active`

    Callers pick the model; the mapping between the two lives here, once, so
    that "hide deleted unless asked" is a single rule rather than a convention
    each module restates in whichever spelling its model happens to use.

    Returns None when the answer is "no clause": either `is_deleted` is None,
    meaning both are wanted, or the model records neither marker.

    Note that HistoryModel also exposes `active`, but as a property computed
    from `is_deleted` rather than a column - hence the field lookup rather than
    `hasattr`, and hence `is_deleted` being checked first.

    VersionedModel is deliberately absent. Its `validity_to` looks like a third
    spelling of the same idea, but it is not: save_history() sets validity_to
    on a superseded *version*, and delete_history() sets it on a *deleted* row,
    so both are non-null and the two cases differ only by validity_from ==
    validity_to. Mapping it here would turn "show deleted" into "show deleted
    and every historical version" on that family - which is showHistory, a
    different feature. Use filter_validity for those models.
    """
    if model is None or is_deleted is None:
        return None
    columns = {f.name for f in model._meta.get_fields()}
    if "is_deleted" in columns:
        return Q(is_deleted=is_deleted)
    if "active" in columns:
        return Q(active=not is_deleted)
    return None


def append_validity_filter(**kwargs):
    """Scope filters for a HistoryBusinessModel query.

    Besides the date validity, this decides whether soft-deleted rows are in
    scope. `is_deleted` defaults to False, so a caller that says nothing keeps
    hiding them; passing the client's own value is what makes a "show deleted"
    filter work, and None drops the clause to return both. A lookup by `id` or
    `uuid` that says nothing returns the record whether it is deleted or not.

    It is the one place that decision is made, rather than each model's
    get_queryset forcing it: a queryset that has already been narrowed to
    is_deleted=False cannot be widened again by a filter argument, which is
    exactly how "show deleted" came to return an empty list (OP-3180).

    Pass `is_deleted=None` for a model that has no such column - the legacy
    OpenIMISModel family marks deletion with `active` / `validity_to` instead,
    and filtering is_deleted there raises FieldError.
    """
    default_filter = kwargs.pop("applyDefaultValidityFilter", False)
    date_valid_from = kwargs.pop("dateValidFrom__Gte", None)
    date_valid_to = kwargs.pop("dateValidTo__Lte", None)
    model = kwargs.pop("model", None)
    # The GraphQL argument arrives camelCased; the snake_case spelling is for
    # Python callers. A sentinel keeps an explicit isDeleted=None meaningful.
    is_deleted = kwargs.pop("isDeleted", _UNSET)
    if is_deleted is _UNSET:
        is_deleted = kwargs.pop("is_deleted", _UNSET)
    if is_deleted is _UNSET:
        # A record asked for by its id is returned whatever its deletion state: a
        # detail page opened from a "show deleted" list sends no isDeleted, and
        # hiding the row left it loading for ever (OP-3256). Lists keep the default.
        is_deleted = None if (kwargs.get("id") or kwargs.get("uuid")) else False
    kwargs.pop("is_deleted", None)
    filters = []
    # check if we can use default filter validity
    if date_valid_from is None and date_valid_to is None:
        if default_filter:
            filters = [*filter_validity_business_model()]
        else:
            filters = []
    else:
        filters = [*filter_validity_business_model(
            dateValidFrom__Gte=date_valid_from,
            dateValidTo__Lte=date_valid_to)
        ]

    # With a model, the marker it actually uses; without one, is_deleted - the
    # right answer for every HistoryBusinessModel caller, which is all of them
    # today. Passing model= is the explicit form and the only one that works
    # for a legacy model.
    if model is not None:
        clause = deleted_filter(model, is_deleted)
    elif is_deleted is not None:
        clause = Q(is_deleted=is_deleted)
    else:
        clause = None
    if clause is not None:
        filters.append(clause)

    return filters


def flatten_dict(d, parent_key="", sep="."):
    """Flatten a nested dictionary."""
    items = []
    for k, v in d.items():
        new_key = f"{parent_key}{sep}{k}" if parent_key else k
        if isinstance(v, (dict, Mapping)):
            items.extend(flatten_dict(v, new_key, sep=sep).items())
        else:
            items.append((new_key, v))
    return dict(items)


def filter_is_deleted(arg="is_deleted", **kwargs):
    is_deleted = kwargs.get(arg)
    if is_deleted is None:
        is_deleted = False
    return Q(is_deleted=is_deleted)


def prefix_filterset(prefix, filterset):
    if type(filterset) is dict:
        return {(prefix + k): v for k, v in filterset.items()}
    elif type(filterset) is list:
        return [(prefix + x) for x in filterset]
    else:
        return filterset


def assert_string_length(str_value, length):
    if length and len(str_value) > length:
        raise Exception(
            _("core.string.over_max_length")
            % {"value": str_value, "max_length": length}
        )


PATIENT_CATEGORY_MASK_MALE = 1
PATIENT_CATEGORY_MASK_FEMALE = 2
PATIENT_CATEGORY_MASK_ADULT = 4
PATIENT_CATEGORY_MASK_MINOR = 8


def patient_category_mask(insuree, target_date):
    if type(target_date) is str:
        from core import datetime

        # TODO: this should be nicer
        target_date = datetime.date(*[int(x) for x in target_date.split("-")])
    mask = 0
    if not insuree.gender:
        raise NotImplementedError(_("core.insuree.unknown_gender"))
    if not insuree.dob:
        raise NotImplementedError(_("core.insuree.unknown_dob"))

    if insuree.gender.code in ("M", "O"):
        mask = mask | PATIENT_CATEGORY_MASK_MALE
    else:
        mask = mask | PATIENT_CATEGORY_MASK_FEMALE

    if insuree.is_adult(target_date):
        mask = mask | PATIENT_CATEGORY_MASK_ADULT
    else:
        mask = mask | PATIENT_CATEGORY_MASK_MINOR
    return mask


class CachedManager(models.Manager):
    UNIQUE_FIELDS = {"pk", "id", "uuid"}
    CACHED_FK = {}

    def get(self, *args, **kwargs):
        """
        Overrides get() to use cache for single exact lookups on pk, id, or uuid.
        Returns a single instance or raises DoesNotExist/MultipleObjectsReturned.
        """
        if not getattr(self.model, "USE_CACHE", False):
            return super().get(*args, **kwargs)
        is_simple, key, value, field, lookup = self._is_simple_lookup(args, kwargs)

        if is_simple and lookup == "exact":
            # Try cache lookup for exact queries
            cache_result = self._handle_cache_lookup(field, value, lookup)
            if cache_result is not None:
                cached_qs = cache_result
                logger.debug(
                    "Cache hit for get() with key: %s",
                    get_cache_key(self.model, self._normalize_value(value)),
                )
                return list(cached_qs)[0]  # Use first() to get single instance

        # Fallback to default get() for non-simple queries or cache miss
        instance = super().get(*args, **kwargs)

        # Cache the instance for future lookups
        instance.update_cache()
        return instance

    def _normalize_value(self, value):
        """Normalize value for cache key."""
        if isinstance(value, (str, uuid.UUID)):
            return str(value).lower()
        try:
            return int(value)
        except (ValueError, TypeError):
            return value

    def _is_simple_lookup(self, args, kwargs):
        """Check if query is a single exact or in lookup on unique fields."""
        if kwargs and len(kwargs) == 1:
            key = list(kwargs.keys())[0]
            field = key.split("__")[0] if "__" in key else key
            lookup = key.split("__")[-1] if "__" in key else "exact"
            return (
                field in self.UNIQUE_FIELDS and lookup in {"exact", "in"},
                key,
                kwargs.get(key),
                field,
                lookup,
            )
        elif args and len(args) == 1 and isinstance(args[0], Q):
            if len(args[0].children) == 1 and isinstance(args[0].children[0], tuple):
                field, value = args[0].children[0]
                lookup = field.split("__")[-1] if "__" in field else "exact"
                field = field.split("__")[0]
                return (
                    field in self.UNIQUE_FIELDS and lookup in {"exact", "in"},
                    field,
                    value,
                    field,
                    lookup,
                )
            else:
                logger.debug("Complex Q object detected: %s", args[0].children)
        return False, None, None, None, None

    def _instances_to_queryset(self, instances, ordered=False):
        """Convert a list of model instances to a QuerySet without hitting the database."""
        if not instances:
            return self.get_queryset().none()
        qs = self.get_queryset().filter(pk__in=[instance.pk for instance in instances])
        if ordered:
            qs = qs.order_by("pk")
            qs._result_cache = sorted(instances, key=lambda instance: instance.pk)
        else:
            qs._result_cache = list(instances)
        return qs

    # In CachedManager, update _handle_cache_lookup for 'exact' (similar changes for 'in' below)
    def _handle_cache_lookup(self, field, value, lookup):
        """Handle cache lookup for exact or in queries."""
        if lookup == "exact":
            cache_key = get_cache_key(self.model, self._normalize_value(value))
            cached_data = cache_get(cache_key)
            if cached_data:
                if isinstance(cached_data, dict):
                    # Instantiate from dict to ensure proper __init__ and dirtyfields state
                    cached_instance = self.model(**cached_data)
                    cached_instance._state.adding = (
                        False  # Mark as not new (DB-loaded simulation)
                    )
                    if hasattr(cached_instance, "_state"):
                        cached_instance._state.db = (
                            "default"  # Optional: Set DB alias if needed
                        )

                    get_cached_foreign_keys([cached_instance], self.CACHED_FK)
                    logger.debug("Cache hit for key: %s", cache_key)
                    return self._instances_to_queryset([cached_instance], True)
                elif isinstance(cached_data, (uuid.UUID, str)):
                    return self._handle_cache_lookup("pk", cached_data, lookup)
                else:
                    logger.error("Wrong type in cache for key: %s", cache_key)
                    return None
            return None

        if lookup == "in":
            if not isinstance(value, (list, tuple, set)):
                return None
            values = [self._normalize_value(v) for v in value]
            cache_keys = [get_cache_key(self.model, v) for v in values]
            cached_results = cache_get_many(cache_keys)
            cached_instances = []
            uncached_values = []

            for v, ck in zip(values, cache_keys):
                data = cached_results.get(ck)
                if data:
                    if isinstance(data, dict):
                        instance = self.model(**data)
                        instance._state.adding = False
                        if hasattr(instance, "_state"):
                            instance._state.db = "default"
                        cached_instances.append(instance)
                        logger.debug("Cache hit for key: %s", ck)
                    elif isinstance(data, (uuid.UUID, str)):
                        cache_result = self._handle_cache_lookup(
                            "pk", data, "exact"
                        )  # Note: Use 'exact' for recursion
                        if cache_result:
                            cached_instances.extend(cache_result._result_cache)
                            logger.debug("Cache hit for key: %s", ck)
                        else:
                            uncached_values.append(v)
                    else:
                        logger.error("Wrong type in cache for key: %s", ck)
                        uncached_values.append(v)
                else:
                    uncached_values.append(v)

            # one batch for the whole page: resolving per row is an N+1
            get_cached_foreign_keys(cached_instances, self.CACHED_FK)

            qs = self.get_queryset().none()
            if cached_instances:
                qs = self._instances_to_queryset(cached_instances)
            return qs, uncached_values, field

        return None

    def filter(self, *args, **kwargs):
        """
        Overrides filter() to use cache for single exact or in lookups on pk, id, or uuid.
        Returns a QuerySet to support chaining without unnecessary DB queries.
        """
        if getattr(self.model, "USE_CACHE", False):
            is_simple, key, value, field, lookup = self._is_simple_lookup(args, kwargs)
        else:
            is_simple = False
        if not is_simple:
            return super().filter(*args, **kwargs)

        # Try cache lookup
        cache_result = self._handle_cache_lookup(field, value, lookup)
        if cache_result is None:
            # Fallback to default filter for invalid lookups or cache miss
            return super().filter(*args, **kwargs)

        if lookup == "exact":
            cached_qs = cache_result
            if cached_qs is not None:
                return cached_qs
            # Cache miss, query DB and cache
            qs = super().filter(*args, **kwargs)
            if qs.exists():
                instance = qs.first()
                instance.update_cache()
            return qs

        # Handle in lookup
        cached_qs, uncached_values, field = cache_result
        if uncached_values:
            db_filter = {f"{field}__in": uncached_values}
            db_qs = super().filter(**db_filter)

            db_instances = list(db_qs)
            for instance in db_instances:
                instance.update_cache()
            # Combine cached and DB instances into a single QuerySet
            if cached_qs:
                all_instances = cached_qs._result_cache + db_instances
            else:
                all_instances = db_instances
            cached_qs = self._instances_to_queryset(all_instances, True)

        return cached_qs

    def get_from_cache(self, **kwargs):
        """
        Utility method to fetch instances from cache or DB using ORM-like syntax.
        Returns a QuerySet.
        """
        is_simple, key, value, field, lookup = self._is_simple_lookup((), kwargs)
        if not is_simple:
            return None

        cache_result = self._handle_cache_lookup(field, value, lookup)
        if cache_result is None:
            return None

        if lookup == "exact":
            cached_qs = cache_result
            if cached_qs is not None:
                return cached_qs
            return None

        cached_qs, uncached_values, field = cache_result
        if uncached_values:
            return None

        return cached_qs


def get_cached_foreign_keys(instances, fk_field_names):
    """
    Attach ForeignKey-related objects to several instances at once.

    Resolving them one instance at a time is an N+1: reconstructing a page of
    cached objects would issue one query per row. This reads the related
    objects from the cache in a single round trip and fetches whatever is left
    with a single query, then caches those for next time.

    Args:
        instances: model instances of the same model (e.g. a page of Users).
        fk_field_names: names of the ForeignKey fields to attach (e.g. {'i_user'}).
    """
    instances = [i for i in instances if i is not None]
    if not instances or not fk_field_names:
        return

    model = type(instances[0])
    for fk_field_name in fk_field_names:
        try:
            field = model._meta.get_field(fk_field_name)
        except FieldDoesNotExist:
            logger.error(
                "Field %s does not exist on model %s",
                fk_field_name,
                model._meta.model_name,
            )
            continue

        if not isinstance(field, ForeignKey):
            logger.error(
                "Field %s on model %s is not a ForeignKey",
                fk_field_name,
                model._meta.model_name,
            )
            continue

        related_model = field.related_model
        if not getattr(related_model, "USE_CACHE", False):
            logger.debug("Related model %s is not cached", related_model.__name__)
            continue

        # group the instances by the value of the FK column (attname, e.g. i_user_id)
        wanted = {}
        for instance in instances:
            fk_value = getattr(instance, field.attname, None)
            if fk_value is not None:
                wanted.setdefault(fk_value, []).append(instance)
        if not wanted:
            continue

        resolved, missing = _related_from_cache(related_model, wanted)
        if missing:
            # one query for every miss, and cache them so the next page is free
            for related in related_model.objects.filter(pk__in=missing):
                related.update_cache()
                resolved[related.pk] = related

        for fk_value, holders in wanted.items():
            related = resolved.get(fk_value)
            if related is None:
                continue
            for instance in holders:
                # populates Django's relation cache, so reading
                # instance.<fk_field_name> does not go back to the database
                setattr(instance, field.name, related)


def _related_from_cache(related_model, fk_values):
    """Read related objects from the cache; return (by pk, list of misses)."""
    keys = {value: get_cache_key(related_model, value) for value in fk_values}
    cached = cache_get_many(list(keys.values()))

    resolved = {}
    missing = []
    for fk_value, key in keys.items():
        data = cached.get(key)
        if isinstance(data, dict):
            related = related_model(**data)
            related._state.adding = False
            related._state.db = "default"
            resolved[fk_value] = related
        else:
            missing.append(fk_value)
    return resolved, missing


def get_cached_foreign_key(instance, fk_field_name):
    """
    Attach one ForeignKey-related object to a single instance.

    Thin wrapper over :func:`get_cached_foreign_keys`; prefer that one whenever
    more than a single instance is involved.
    """
    # log the pk, never the instance: User.__str__ reads i_user, which is the
    # very query this function exists to avoid
    logger.debug(
        "get_cached_foreign_key called: instance=%s(pk=%s), fk_field_name=%s",
        type(instance).__name__,
        instance.pk,
        fk_field_name,
    )
    get_cached_foreign_keys([instance], [fk_field_name])
    return getattr(instance, fk_field_name, None)


def clean_fk(instance):
    """
    Returns a dictionary representation of a Django model instance
    with ForeignKey fields as _id and excluding relational fields.

    Args:
        instance: A Django model instance.

    Returns:
        dict: A dictionary containing field values suitable for model instantiation.
    """
    field_values = {}
    for field in instance._meta.get_fields():
        if not isinstance(
            field,
            (
                models.ForeignKey,
                models.ManyToOneRel,
                models.ManyToManyRel,
                models.ManyToManyField,
            ),
        ):
            field_values[field.name] = getattr(instance, field.name)
        elif getattr(instance, f"{field.name}_id", None) is not None:
            field_values[f"{field.name}_id"] = getattr(instance, f"{field.name}_id")
    return field_values


class GenerateUUIDv7(Func):
    """
    Cross-database UUIDv7 generator.

    Usage:
        from yourapp.db_functions import GenerateUUIDv7

        class YourModel(models.Model):
            id = models.UUIDField(
                primary_key=True,
                db_default=GenerateUUIDv7(),
                editable=False,
            )
    """
    output_field = UUIDField()
    template = '%(function)s()'

    def as_sql(self, compiler, connection, **extra_context):
        vendor = db_connection.vendor

        if vendor == 'postgresql':
            # PostgreSQL 18+ has native uuidv7()
            # Older versions use our custom uuid_generate_v7()
            pg_version = getattr(connection, 'pg_version', 0)
            if pg_version >= 180000:
                function = 'uuidv7'
            else:
                function = 'uuid_generate_v7'

        elif vendor == 'microsoft':
            # SQL Server - uses our custom function
            # Change to 'dbo.uuid_v8mssql' if you want the optimized version
            # for better clustered index performance
            function = 'dbo.uuid_v7'

        else:
            # Fallback for other databases (or raise error)
            function = 'uuid_generate_v7'

        extra_context['function'] = function
        return super().as_sql(compiler, connection, **extra_context)


class RandomUUID(Func):
    """Cross-database random UUID for Django 4.2"""
    function = None  # Will be overridden per backend
    output_field = UUIDField()
    arity = 0

    def as_postgresql(self, compiler, connection, **extra_context):
        # PostgreSQL 13+ has gen_random_uuid() built-in
        return self.as_sql(compiler, connection, function='gen_random_uuid', **extra_context)

    def as_microsoft(self, compiler, connection, **extra_context):  # MSSQL
        return self.as_sql(compiler, connection, function='NEWID', **extra_context)

    # Optional: fallback for other DBs (e.g. SQLite for dev)
    def as_sql(self, compiler, connection, **extra_context):
        # if connection.vendor == 'postgresql':
        #     return self.as_postgresql(compiler, connection, **extra_context)
        # elif connection.vendor in ('microsoft', 'mssql'):
        #     return self.as_microsoft(compiler, connection, **extra_context)
        if extra_context.get('function', self.function) is None:
            # You can raise or use a default
            raise NotImplementedError(f"RandomUUID not supported on {connection.vendor}")
        return super().as_sql(compiler, connection, **extra_context)


class CachedModelMixin:
    USE_CACHE = getattr(settings, "CACHE_OBJECT_DEFAULT", False)
    UNIQUE_FIELDS = {"id", "uuid", "pk"}

    @classmethod
    def bulk_update_cache(cls, objs):
        """
        Efficiently update caches for a list of updated objects after bulk_update.
        Call this manually after your manager's bulk_update if needed,
        or integrate into the manager method.
        """
        if not cls.USE_CACHE or not objs:
            return

        now = getattr(settings, "CACHE_OBJECT_TTL", 3600)  # default 1 hour (3600s)

        # Get unique fields once
        unique_fields = getattr(cls, "UNIQUE_FIELDS")

        # Primary caches: key(pk) -> full cleaned object
        primary_data = {}
        for obj in objs:
            if obj.pk:
                primary_data[get_cache_key(cls, obj.pk)] = clean_fk(obj)

        if primary_data:
            cache_set_many(primary_data, timeout=now)

        # Secondary caches: key(field_value) -> pk  (only if value != pk)
        secondary_data = {}
        for obj in objs:
            if not obj.pk:
                continue
            for f in unique_fields:
                try:
                    val = getattr(obj, f)
                except AttributeError:
                    continue  # skip if field doesn't exist (e.g. property)
                if val != obj.pk:  # your original condition
                    key = get_cache_key(cls, val)
                    secondary_data[key] = obj.pk

        if secondary_data:
            cache_set_many(secondary_data, timeout=now)

        logger.debug("Bulk cached %d instances of %s", len(objs), cls.__name__)

    def update_cache(self):
        """
        Updates the cache for this object after saving.
        """
        if self.USE_CACHE:
            ttl = getattr(settings, "CACHE_OBJECT_TTL", 3600)  # default 1 hour (3600s)
            cache_set(
                get_cache_key(self.__class__, self.pk),
                clean_fk(self),
                timeout=ttl,
            )
            for key in self._alias_cache_keys():
                cache_set(key, self.pk, timeout=ttl)
            logger.debug("Saved and cached instance: %s", self)

    def _alias_cache_keys(self):
        """
        Cache keys of the alias entries (unique field value -> pk).

        They are what lets a lookup by uuid or username resolve to the cached
        object, so they are written and dropped together with the primary one.
        """
        unique_fields = getattr(self, "UNIQUE_FIELDS", {"id", "uuid", "pk"})
        keys = []
        for f in unique_fields:
            # getattr with a default: UNIQUE_FIELDS may name a property
            value = getattr(self, f, self.pk)
            if self.pk != value:
                keys.append(get_cache_key(self.__class__, value))
        return keys

    def delete_cache(self):
        """
        Deletes the cache entries for this object.
        """
        if self.USE_CACHE:
            # get_cache_key is the only key builder: the primary entry is
            # written under it, and a hand built key silently deleted nothing
            keys = [get_cache_key(self.__class__, self.pk)] + self._alias_cache_keys()
            cache_delete_many(keys)
            logger.debug("Removed instance from cache: %s", keys)

    class Meta:
        abstract = True


class ExtendedConnection(graphene.Connection):
    """
    Adds total_count and edge_count to Graphene connections. To use, simply add to the
    Graphene object definition Meta:
    `connection_class = ExtendedConnection`
    """

    class Meta:
        abstract = True

    total_count = graphene.Int()
    edge_count = graphene.Int()

    def resolve_total_count(self, info, **kwargs):
        if not info.context.user.is_authenticated:
            raise AuthenticationRequired()
        return self.length

    def resolve_edge_count(self, info, **kwargs):
        if not info.context.user.is_authenticated:
            raise AuthenticationRequired()
        return len(self.edges)


def block_update(update_dict, current_object, attribute_name, Ex=ValueError):
    if attribute_name in update_dict and update_dict["code"] != getattr(
        current_object, attribute_name
    ):
        raise Ex("That {attribute_name} field is not editable")


def get_scheduler_method_ref(name):
    """
    Use to retrieve the method reference from a str name. This is necessary when the module cannot be imported from
    that location.
    :param name: claim.module.submodule.method or similar name
    :return: reference to the method
    """
    split_name = name.split(".")
    module = __import__(".".join(split_name[:-1]))
    for subitem in split_name[1:]:
        module = getattr(module, subitem)
    return module


class ExtendedRelayConnection(graphene.relay.Connection):
    """
    Adds total_count and edge_count to Graphene Relay connections.
    """
    class Meta:
        abstract = True

    total_count = graphene.Int()
    edge_count = graphene.Int()

    def resolve_total_count(self, info, **kwargs):
        return len(self.iterable)

    def resolve_edge_count(self, info, **kwargs):
        return len(self.edges)


def get_first_or_default_language():
    from core.models import Language

    sorted_languages = Language.objects.filter(sort_order__isnull=False)
    if sorted_languages.exists():
        return sorted_languages.order_by("sort_order").first()
    else:
        return Language.objects.first()


# Role rights are seeded (solution-builder fixtures and the permission maps),
# never migrated. Both helpers are kept because some forty historical
# migrations import them, but they do nothing: they looked their role up by
# `IsSystem`, and a legacy label on a role must not decide which rights that
# role carries. The insert side has been inert for a while; the remove side
# followed it, since a reverse that deletes seeded rights the forward never
# created only takes rights away.


def insert_role_right_for_system(system_role, right_id, apps):
    """No-op. Kept for the migrations that still import it."""


def remove_role_right_for_system(system_role, right_id, apps):
    """No-op. Kept for the migrations that still import it."""


def convert_to_python_value(string):
    try:
        value = ast.literal_eval(string)
        return value
    except (SyntaxError, ValueError):
        return string


def is_valid_uuid(string):
    try:
        uuid.UUID(str(string))
        return True
    except ValueError:
        return False


def validate_json_schema(schema):
    try:
        if not isinstance(schema, dict):
            schema = json.loads(schema)
        jsonschema.Draft7Validator.check_schema(schema)
        return []
    except jsonschema.exceptions.SchemaError as schema_error:
        return [
            {
                "message": _("core.utils.schema_validation.invalid_schema")
                % {"error": str(schema_error)}
            }
        ]
    except ValueError as json_error:
        return [
            {
                "message": _("core.utils.schema_validation.invalid_json")
                % {"error": str(json_error)}
            }
        ]


def to_json_safe_value(value):
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


class CustomPasswordValidator:
    def __init__(self, uppercase=0, lowercase=0, digits=0, symbols=0):
        self.schema = PasswordValidator()
        self.requirements = {
            "PASSWORD_UPPERCASE": "uppercase",
            "PASSWORD_LOWERCASE": "lowercase",
            "PASSWORD_DIGITS": "digits",
            "PASSWORD_SYMBOLS": "symbols",
        }
        self.set_password_policy()

    def set_password_policy(self):
        self.schema.min(settings.PASSWORD_MIN_LENGTH)
        for setting, method in self.requirements.items():
            if getattr(settings, setting) > 0:
                getattr(self.schema.has(), method)()

    def validate(self, password, user=None):
        if not self.schema.validate(password):
            raise ValidationError(self.get_help_text())
        zxcvbn_result = zxcvbn(password)
        if zxcvbn_result["score"] < 3:
            raise ValidationError(
                "Password is too weak. Avoid common patterns and dictionary words."
            )

    def get_help_text(self):
        return (
            f"Your password must be at least {settings.PASSWORD_MIN_LENGTH} characters long, "
            f"contain at least {settings.PASSWORD_UPPERCASE} uppercase letter(s), "
            f"{settings.PASSWORD_LOWERCASE} lowercase letter(s), "
            f"{settings.PASSWORD_DIGITS} number(s), and "
            f"{settings.PASSWORD_SYMBOLS} special character(s)."
        )


class DefaultStorageFileHandler:
    def __init__(self, file_path):
        self.file_path = file_path

    def save_file(self, file):
        self.check_file_path()
        default_storage.save(self.file_path, file)
        file.seek(0)

    def remove_file(self):
        if default_storage.exists(self.file_path):
            default_storage.delete(self.file_path)

    def get_file_content(self):
        if not default_storage.exists(self.file_path):
            raise FileNotFoundError("File does not exist at the specified path.")
        with default_storage.open(self.file_path, "rb") as source:
            return source.read()

    def get_file_response_csv(self, file_name=None):
        if not default_storage.exists(self.file_path):
            raise FileNotFoundError("File does not exist at the specified path.")
        response = FileResponse(default_storage.open(self.file_path, "rb"))
        response["Content-Type"] = "text/csv"
        response["Content-Disposition"] = (
            f'attachment; filename="{file_name if file_name else "default.csv"}"'
        )
        return response

    def check_file_path(self):
        if default_storage.exists(self.file_path):
            raise FileExistsError("File already exists at the specified path.")

    @staticmethod
    def list_files(directory):
        """
        Get a list of files in the specified directory within default storage.
        """
        return default_storage.listdir(directory)


class ConfigUtilMixin:
    @classmethod
    def _load_config_fields(cls, default_cfg: Dict[str, Any]):
        """
        Load all config fields that match current AppConfig class fields, all custom fields have to be loaded separately
        """
        for field in default_cfg:
            if hasattr(cls, field):
                setattr(cls, field, default_cfg[field])

    @classmethod
    def _load_config_function(cls, function_name, path):
        """
        Load a function specified as module path into config.
        Example:
        "core.apps.function" will be loaded as "from core.apps import function" and assigned as "cls.function_name"
        """
        try:
            mod, name = path.rsplit(".", 1)
            if not mod or not name:
                raise ImportError(
                    "Invalid function path, module and function name are required"
                )
            module = import_module(mod)
            function = getattr(module, name)
            setattr(cls, function_name, function)
        except ImportError as e:
            logger.error(
                "Failed to configure function '%s' as '%s.%s': %s",
                path,
                cls.__name__,
                function_name,
                str(e),
            )


def clear_cache(instance):
    cache_delete(get_cache_key(instance.__class__, instance.pk))


def get_cache_key(model, id):
    return f"cs_{model.__name__}_{str(id).lower()}"


@lru_cache(maxsize=1)
def collect_all_gql_permissions():
    excluded_apps = [
        "health_check.cache",
        "health_check",
        "health_check.db",
        "test_without_migrations",
        "rules",
        "graphene_django",
        "rest_framework",
        "health_check.storage",
        "channels",
        "graphql_jwt.refresh_token.apps.RefreshTokenConfig",
    ]

    from django.apps import apps as django_apps

    permissions_dict = {}
    for app_config in django_apps.get_app_configs():
        app = app_config.name
        if app.startswith("django") or app in excluded_apps:
            continue
        app_perms = {}
        for attr in dir(app_config):
            if not attr.endswith("_perms"):
                continue
            try:
                value = getattr(app_config, attr)
            except Exception:
                continue
            if isinstance(value, (list, tuple)):
                app_perms[attr] = [str(perm) for perm in value]
        if app_perms:
            permissions_dict[app] = app_perms

    return permissions_dict


def permissions_map_key(app, perm_name):
    """`<app>.<operation>` key of a `*_perms` config attribute in the permissions map."""
    if perm_name.endswith('_perms'):
        if perm_name.startswith('gql_'):
            # gql_query_module_operation_perms -> module.operation
            operation = perm_name[4:-6]
        else:
            # special perms like registers_perms -> app.operation
            operation = perm_name[:-6]
    else:
        operation = perm_name
    if operation.startswith('mutation_'):
        operation = operation[9:]
    if operation.startswith('query_'):
        operation = operation[6:]
    return f"{app}.{operation}"


def build_permissions_map():
    """`<app>.<operation>` -> right id for the modules loaded, sorted by key.

    The map depends on the installed modules, so it is generated when needed
    (`manage.py generate_permissions_map`, tests) and never committed.
    """
    permissions_map = {}
    for app, app_perms in collect_all_gql_permissions().items():
        for perm_name, perm_ids in app_perms.items():
            key = permissions_map_key(app, perm_name)
            if isinstance(perm_ids, list):
                for perm_id in perm_ids:
                    permissions_map[key] = perm_id
            else:
                permissions_map[key] = perm_ids
    return dict(sorted(permissions_map.items()))


@lru_cache(maxsize=1)
def to_list_permissions():
    """Convert collected permissions to a set of all permission IDs."""
    permissions_dict = collect_all_gql_permissions()
    all_perms = set()
    for app_perms in permissions_dict.values():
        for perm_ids in app_perms.values():
            for perm_id in perm_ids:
                all_perms.add(int(perm_id))
    return sorted(list(all_perms))


def migrate_from_versioned_to_history(model_class, history_model_class):
    """
    Migrates records with non-null validity_to to the history model for the given model class.

    Args:
        model_class: The Django model class to migrate (e.g., InteractiveUser).
        history_model_class: The corresponding history model class (e.g., HistoricalInteractiveUser).

    Returns:
        str: A message indicating the number of records migrated.
    """
    records_to_migrate = model_class.objects.filter(validity_to__isnull=False)
    migrated_count = 0

    with transaction.atomic():
        for record in records_to_migrate:
            try:
                # Create a history record
                history_record = history_model_class()

                # Copy all fields from the original record
                for field in record._meta.get_fields():
                    if field.name not in ['history']:  # Skip id and history fields
                        if field.is_relation:
                            if field.many_to_one or field.one_to_one:
                                try:
                                    setattr(history_record, field.name, getattr(record, field.name))
                                except Exception as e:
                                    logger.warning(f"Failed to copy relation field {field.name}: {e}")
                        else:
                            setattr(history_record, field.name, getattr(record, field.name))

                # Set history-specific fields
                history_record.history_date = record.validity_to or datetime.datetime.now()
                history_record.history_change_reason = "Migrated to history"
                history_record.history_type = '~'  # Update operation

                # Save the history record
                history_record.save()

                # Update change reason
                # update_change_reason(history_record, "Migrated to history")

                # Delete the original record from the main table
                record.delete()
                migrated_count += 1

            except Exception as e:
                logger.error(f"Error migrating record {record.id}: {e}")
                raise

    result = f"Migrated {migrated_count} records to history for {model_class.__name__}"
    logger.info(result)
    return result


def subtract_date_ranges(main_range, date_ranges):
    from core import to_date

    main_start = to_date(main_range[0])
    main_end = to_date(main_range[1])
    result = []
    current = main_start

    sorted_ranges = sorted(date_ranges, key=lambda x: to_date(x[0]))

    for start, end in sorted_ranges:
        start = to_date(start)
        end = to_date(end)
        if current < start:
            result.append((current, min(start, main_end)))

        current = max(current, end)

        if current >= main_end:
            break

    if current < main_end:
        result.append((current, main_end))

    return result
