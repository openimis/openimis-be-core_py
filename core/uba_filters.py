"""
Row level filtering driven by the UBA links.

`UserBusinessAccess` says which business objects a user acts on. Turning that into a
queryset filter is the same operation in every module - "keep the rows whose health
facility / village / ... is one the user is linked to" - so it lives here rather than
being re-derived per module.

The single knob a caller needs is `prefix`, the field path from the model being filtered
to the linked object, because the linked object is rarely the model itself:

    Claim  -> health facility : prefix='health_facility'
    Family -> village         : prefix='location'
    Insuree-> village         : prefix='family__location'
    HealthFacility            : prefix='' (the model *is* the linked object)

`build_uba_filter_query` returns None when the user holds no link of that type, which is
what tells a caller to fall back to its usual location based row security instead of
narrowing to an empty set.
"""
import logging

from django.core.exceptions import ValidationError
from django.db.models import Q

logger = logging.getLogger(__name__)


def _content_types(link_types, model_label):
    from .models.user_business_access import business_map_content_types

    return business_map_content_types(model_label, link_types)


def _typed_object_ids(content_type, stored):
    """
    `object_id` is a CharField; give the ids back in the type of the linked model's
    primary key, so a filter on an integer key compares integers. Values that cannot
    be the key of that model (a uuid stored for an integer key) are dropped.
    """
    model = content_type.model_class() if content_type is not None else None
    pk_field = model._meta.pk if model is not None else None
    if pk_field is None:
        # no model to type against: integers where they look like integers
        return {int(value) if str(value).isdigit() else str(value) for value in stored}
    object_ids = set()
    for value in stored:
        try:
            object_ids.add(pk_field.to_python(value))
        except (ValidationError, ValueError, TypeError):
            logger.debug("UBA object_id %r is not a %s key, ignored", value, model.__name__)
    return object_ids


def business_access_object_ids(user, link_types=None, model_label=None, now=None):
    """
    Primary keys of the business objects `user` holds a valid link on.

    `link_types` is a code or a list of codes, `model_label` an `<app_label>.<model>`;
    leaving the label out lets the registry (`core.uba_link_types`) say which models the
    demanded credentials are declared on, so a caller only names the credential.

    Only active links inside their validity window count, `UserBusinessAccess` owning
    that definition. `object_id` being a CharField, the ids are returned in the type of
    the linked model's primary key (int, UUID, ...).
    """
    from .models.user_business_access import UserBusinessAccess
    from .uba_link_types import normalize_link_types

    link_types = normalize_link_types(link_types)
    object_ids = set()
    for content_type in _content_types(link_types, model_label):
        stored = UserBusinessAccess.filter_for_user(
            user, content_type=content_type, link_types=link_types, now=now
        ).values_list("object_id", flat=True)
        object_ids.update(_typed_object_ids(content_type, stored))
    return sorted(object_ids, key=str)


def build_uba_filter_query(user, link_types=None, model_label=None, prefix='',
                           queryset=None, include_null=False, now=None):
    """
    Narrow rows down to the business objects `user` holds a valid UBA link on.

    `prefix` is the field path from the filtered model to the linked object, '' when the
    model is the linked object itself. It also accepts several paths, OR'ed together, for
    the models reachable by more than one route - an insuree is located either by its own
    village or by its family's. `include_null` additionally keeps the rows whose path is
    null, off by default: on a narrowing filter a missing link target is not a match.

    Returns the `Q` (or the filtered `queryset` when one is given) when the user holds at
    least one such link, and None when they hold none - the caller then keeps whatever
    row security it applies otherwise, rather than filtering everything out.

    The links are read once whatever the number of paths, so adding a path costs a join,
    not a query.
    """
    object_ids = business_access_object_ids(user, link_types, model_label, now=now)
    if not object_ids:
        return None
    uba_filter = uba_filter_from_object_ids(object_ids, prefix=prefix, include_null=include_null)
    if queryset is not None:
        return queryset.filter(uba_filter)
    return uba_filter


def uba_filter_from_object_ids(object_ids, prefix='', include_null=False):
    """
    The `Q` narrowing `prefix` down to `object_ids`.

    Split out of `build_uba_filter_query` because a caller that already resolved the ids
    itself - `location` widens them up and down the tree before filtering - should not
    have to restate how a path is turned into a lookup.
    """
    prefixes = [prefix] if isinstance(prefix, str) else list(prefix) or ['']
    uba_filter = Q()
    for path in prefixes:
        path_filter = Q((f"{path}__pk__in" if path else "pk__in", object_ids))
        if include_null:
            path_filter |= Q((f"{path}__isnull" if path else "pk__isnull", True))
        uba_filter |= path_filter
    return uba_filter


def has_business_access_links(user, link_types=None, model_label=None, now=None):
    """Does `user` hold any valid link of that type ? Cheaper than building the id list."""
    from .models.user_business_access import UserBusinessAccess
    from .uba_link_types import normalize_link_types

    link_types = normalize_link_types(link_types)
    for content_type in _content_types(link_types, model_label):
        if UserBusinessAccess.filter_for_user(
            user, content_type=content_type, link_types=link_types, now=now
        ).exists():
            return True
    return False


def has_perms_somewhere(user, perms, link_types=None, now=None):
    """
    May `user` exercise `perms` on at least one business object ?

    The question a search or a form lookup asks before any row is known: granted when the
    global bag covers the rights, or when each right sits in the global or the UBA bag and
    the user holds a valid link under `link_types` - the rows are then narrowed to the
    linked objects by the model `get_queryset`, so opening the query grants nothing more.
    A right held in the UBA bag without any link is granted nowhere.
    """
    if isinstance(perms, str):
        perms = [perms]
    if user.has_perms(perms):
        return True
    from .models import InteractiveUser

    i_user = InteractiveUser.is_interactive_user(user)
    if i_user is None:
        return False
    from .access import _right_keys

    uba_rights = {str(right) for right in i_user.uba_rights}
    for perm in perms:
        if not (_right_keys(perm) & uba_rights) and not user.has_perms([perm]):
            return False
    return has_business_access_links(user, link_types, now=now)
