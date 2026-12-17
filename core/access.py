import logging
from datetime import datetime

from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.http import JsonResponse

from core.utils import (
    get_business_access_cache,
    get_content_type_cache,
    get_current_user,
    is_authentication_checked,
    set_authentication_checked,
)
from core.models.user_business_access import UserBusinessAccess, normalize_access_requirements
from core.gql_errors import FORBIDDEN, UNAUTHENTICATED
from core.service_errors import ServiceError

logger = logging.getLogger(__name__)

# Typed originals. The dicts below are rendered from these, so the payload and
# its code can never drift apart; see core.service_errors.
SERVICE_AUTH_ERROR_MODEL = ServiceError(
    code=UNAUTHENTICATED,
    message="Authentication required",
    detail="PermissionDenied",
    include_data=False,  # this payload has never carried a "data" key
)

SERVICE_PERMISSION_ERROR_MODEL = ServiceError(
    code=FORBIDDEN,
    message="Permissions required",
    detail="PermissionDenied",
    include_data=False,
)

# Kept for anything importing the payload directly.
SERVICE_AUTH_ERROR = SERVICE_AUTH_ERROR_MODEL.as_dict()
SERVICE_PERMISSION_ERROR = SERVICE_PERMISSION_ERROR_MODEL.as_dict()

# Shared format for business access checks (the "business map"):
#   [content_type_label, object_ref]
#   [content_type_label or None, object_ref, link_type or [link_types...]]
#   [content_type_label, object_ref, [perm_ids...]]   (deprecated)
# object_ref is the primary key or the uuid of the business object.
ACCESS_REQUIREMENT_FORMAT = (
    "List of [content_type_label, object_ref] or "
    "[content_type_label or None, object_ref, link_type(s)] entries, "
    "where content_type_label is 'app_label.modelname', object_ref the primary key or "
    "uuid of the object and link_type a code registered in core.uba_link_types. "
    "Deprecated: [content_type_label, object_id, [perm_ids...]]."
)


def is_core_user(obj):
    """Detect openIMIS core.User without importing User (avoids circular imports)."""
    if obj is None or isinstance(obj, AnonymousUser):
        return False

    meta = getattr(obj, "_meta", None)
    if meta is not None:
        return getattr(meta, "label_lower", None) == "core.user"

    cls = type(obj)
    return (
        cls.__name__ == "User"
        and cls.__module__.endswith(".models.user")
        and hasattr(obj, "has_perms")
    )


def is_authenticated_user(user):
    return is_core_user(user) and getattr(user, "id", None)


def is_http_request(obj):
    return hasattr(obj, "META") and hasattr(obj, "method")


def resolve_user(user_param, args, kwargs):
    if is_core_user(user_param):
        return user_param

    resolved_user = get_current_user()
    if resolved_user:
        return resolved_user
    if callable(user_param):
        resolved = user_param(*args, **kwargs)
        if resolved:
            return resolved
    elif user_param is not None and isinstance(user_param, str) and args:
        resolved = getattr(args[0], user_param, None)
        if resolved:
            return resolved

    if args and hasattr(args[0], "user") and not is_http_request(args[0]):
        instance = args[0]
        if instance.user:
            return instance.user

    return None


def parse_access_requirement(requirement):
    if not requirement or len(requirement) < 2:
        return None, None, None

    content_type_label = requirement[0]
    object_id = requirement[1]
    perms = requirement[2] if len(requirement) > 2 else None
    return content_type_label, object_id, perms


def _content_type_cache_key(content_type_label=None, *, app_label=None, business_object=None):
    if business_object is not None:
        return ("model", business_object.__class__.__module__, business_object.__class__.__name__)
    if isinstance(content_type_label, ContentType):
        return ("pk", content_type_label.pk)
    if content_type_label is None:
        return None

    label = str(content_type_label)
    if app_label:
        return ("label", app_label, label.rsplit(".", 1)[-1].lower())
    if "." in label:
        app_label, model_name = label.rsplit(".", 1)
        return ("label", app_label, model_name.lower())
    return ("model_name", label.lower())


def _business_access_cache_key(user, content_type, object_id):
    user_id = getattr(user, "pk", None) or getattr(user, "id", None)
    return (user_id, content_type.pk, str(object_id))


def resolve_content_type(content_type_label=None, *, app_label=None, business_object=None):
    if business_object is not None:
        cache_key = _content_type_cache_key(business_object=business_object)
    elif isinstance(content_type_label, ContentType):
        return content_type_label
    elif content_type_label is None:
        return None
    else:
        cache_key = _content_type_cache_key(content_type_label, app_label=app_label)

    if cache_key is not None:
        content_type_cache = get_content_type_cache()
        if cache_key in content_type_cache:
            return content_type_cache[cache_key]

    if business_object is not None:
        content_type = ContentType.objects.get_for_model(business_object.__class__)
    elif isinstance(content_type_label, ContentType):
        content_type = content_type_label
    else:
        label = str(content_type_label)
        if app_label:
            model_name = label.rsplit(".", 1)[-1]
            content_type = ContentType.objects.filter(
                app_label=app_label,
                model=model_name.lower(),
            ).first()
        elif "." in label:
            app_label, model_name = label.rsplit(".", 1)
            content_type = ContentType.objects.filter(
                app_label=app_label,
                model=model_name.lower(),
            ).first()
        else:
            content_type = ContentType.objects.filter(model__iexact=label.lower()).first()

    if cache_key is not None and content_type is not None:
        content_type_cache[cache_key] = content_type
    return content_type


def has_business_access(user, *, content_type=None, object_id=None, business_object=None, now=None):
    if not user:
        return False

    if business_object is not None:
        content_type = resolve_content_type(business_object=business_object)
        object_id = str(business_object.pk)

    if not content_type or object_id is None:
        return False

    cache_key = _business_access_cache_key(user, content_type, object_id)
    business_access_cache = get_business_access_cache()
    if cache_key in business_access_cache:
        return business_access_cache[cache_key]

    now = now or datetime.now()
    has_access = UserBusinessAccess.objects.filter(
        user=user,
        content_type=content_type,
        object_id=str(object_id),
        active=True,
        date_valid_from__lte=now,
    ).filter(
        Q(date_valid_to__isnull=True) | Q(date_valid_to__gte=now)
    ).exists()
    business_access_cache[cache_key] = has_access
    return has_access


def has_role_perms(user, perm_list, *, list_evaluation_or=True):
    if not perm_list:
        raise ValueError("perm_list cannot be empty")
    if getattr(user, "is_superuser", False):
        return True
    if list_evaluation_or:
        return any(user.has_perm(perm) for perm in perm_list)
    return all(user.has_perm(perm) for perm in perm_list)


def satisfies_access_requirement(user, requirement, *, now=None):
    """
    Does `user` hold a link on the object of one business map? No right is checked,
    except by the deprecated form, whose rights must be held globally.

    A map naming link types is answered by `UserBusinessAccess.has_access` (the
    object may be named by uuid, and the model may be left out). The other forms
    keep their first behaviour.
    """
    business_maps = normalize_access_requirements([requirement])
    if not business_maps:
        return False
    if business_maps[0].link_types:
        return UserBusinessAccess.has_access(user, business_maps, now=now)
    content_type_label, object_id, perms = parse_access_requirement(requirement)
    if not content_type_label:
        return False

    if perms and not has_role_perms(user, perms):
        return False
    try:
        app_label, model_name = content_type_label.rsplit(".", 1)
    except Exception:
        raise ValueError("content_type_label must have the format {{app_label}}.{{model_name}}")
    content_type = resolve_content_type(model_name, app_label=app_label)
    if not content_type:
        logger.error("Invalid content type: %s", content_type_label)
        return False

    return has_business_access(
        user,
        content_type=content_type,
        object_id=object_id,
        now=now,
    )


def evaluate_access_requirements(user, access_requirements, *, match_all=False, now=None):
    if not access_requirements:
        return True

    now = now or datetime.now()
    results = [
        satisfies_access_requirement(user, requirement, now=now)
        for requirement in access_requirements
    ]
    return all(results) if match_all else any(results)


def _right_keys(perm):
    """The strings a right may appear as in a rights bag: itself, and its numeric id
    when it is given by its django name."""
    keys = {str(perm)}
    if not str(perm).isdigit():
        from core.rights_sync import right_id_for_permission_name

        right_id = right_id_for_permission_name(str(perm))
        if right_id is not None:
            keys.add(str(right_id))
    return keys


def _uba_access_cache_key(user, business_maps, now):
    if now is not None:
        return None
    user_id = getattr(user, "pk", None) or getattr(user, "id", None)
    return ("uba", user_id, repr(business_maps))


def has_business_access_perms(user, perm_list, access_requirements, *, list_evaluation_or=True, now=None):
    """
    The UBA branch of `User.has_perms`, reached once the global bag has failed.

    A right of `perm_list` the global bag does not cover is still granted when it is
    in the user's UBA bag (`RoleRight.uba = True`) and the user holds a valid
    UserBusinessAccess link on the object of one of the business maps, under one of
    the link types the map demands. The link and the right are two independent
    questions: the link says which credential the user holds on the object, the bag
    which rights that user may exercise on a linked object at all.

    Deprecated maps (`[label, object_id, [perm_ids...]]`) keep their first meaning:
    those rights held globally plus any link on the object grant `perm_list`.
    """
    from core.models.user import InteractiveUser

    business_maps = normalize_access_requirements(access_requirements)
    if not business_maps:
        return False
    for business_map in business_maps:
        if business_map.perms is not None and satisfies_access_requirement(
            user, [business_map.model_label, business_map.object_ref, business_map.perms], now=now
        ):
            return True
    uba_maps = [business_map for business_map in business_maps if business_map.perms is None]
    if not uba_maps or not perm_list:
        return False
    if isinstance(perm_list, str):
        perm_list = [perm_list]
    i_user = InteractiveUser.is_interactive_user(user)
    if i_user is None:
        # rights are carried by the interactive user, a link grants nothing without one
        return False
    uba_bag = {str(right) for right in i_user.uba_rights}
    if not uba_bag:
        return False

    def in_uba_bag(perm):
        return bool(_right_keys(perm) & uba_bag)

    if list_evaluation_or:
        if not any(in_uba_bag(perm) for perm in perm_list):
            return False
    else:
        if not all(user.has_perm(perm) or in_uba_bag(perm) for perm in perm_list):
            return False

    cache_key = _uba_access_cache_key(user, uba_maps, now)
    business_access_cache = get_business_access_cache()
    if cache_key is not None and cache_key in business_access_cache:
        return business_access_cache[cache_key]
    has_access = UserBusinessAccess.has_access(user, uba_maps, now=now)
    if cache_key is not None:
        business_access_cache[cache_key] = has_access
    return has_access


def user_has_permissions(
    user,
    permissions,
    *,
    access_requirements=None,
    list_evaluation_or=True,
):
    if not is_authenticated_user(user):
        return False
    return user.has_perms(
        permissions,
        access_requirements=access_requirements,
        list_evaluation_or=list_evaluation_or,
    )


def authentication_error(for_view=False):
    if for_view:
        return JsonResponse({"error": "Authentication required"}, status=401)
    # A fresh dict each call: the previous shared constant could be mutated by
    # any caller that received it.
    return SERVICE_AUTH_ERROR_MODEL.as_dict()


def permission_error(for_view=False):
    if for_view:
        return JsonResponse({"error": "Forbidden"}, status=403)
    return SERVICE_PERMISSION_ERROR_MODEL.as_dict()


def guard_user_access(
    *,
    user_param,
    args,
    kwargs,
    for_view=False,
    require_auth=True,
    permissions=None,
    access_requirements=None,
    list_evaluation_or=True,
):
    resolved_user = resolve_user(user_param, args, kwargs)

    if require_auth and not is_authentication_checked():
        if not is_authenticated_user(resolved_user):
            return authentication_error(for_view)
        set_authentication_checked()

    if permissions is not None:
        if not user_has_permissions(
            resolved_user,
            permissions,
            access_requirements=access_requirements,
            list_evaluation_or=list_evaluation_or,
        ):
            return permission_error(for_view)
    elif access_requirements:
        if not evaluate_access_requirements(
            resolved_user,
            access_requirements,
            match_all=True,
        ):
            return permission_error(for_view)

    return None
