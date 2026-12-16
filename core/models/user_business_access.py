import logging
from collections import namedtuple
from datetime import datetime

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from ..uba_link_types import get_uba_link_type, is_valid_for, normalize_link_types
from .openimis_model import OpenIMISBusinessModel

logger = logging.getLogger(__name__)

# One business map, normalised. `link_types` is the list of credentials the map
# demands (empty: any credential on the object). `perms` is only set by the
# deprecated `[label, object_id, [perm_ids...]]` form, see
# normalize_access_requirements.
BusinessMap = namedtuple("BusinessMap", ["model_label", "object_ref", "link_types", "perms"])


def resolve_business_content_type(model_label):
    """
    Resolve the `<app_label>.<model>` part of a business map into a ContentType.
    Returns None (and logs) when the label does not match an installed model.
    """
    if isinstance(model_label, ContentType):
        return model_label
    try:
        app_label, model = str(model_label).lower().split(".", 1)
    except ValueError:
        logger.warning("Invalid business map model label '%s', expected '<app_label>.<model>'", model_label)
        return None
    try:
        return ContentType.objects.get_by_natural_key(app_label, model)
    except ContentType.DoesNotExist:
        logger.warning("Business map model label '%s' does not match any installed model", model_label)
        return None


def resolve_business_object_ids(content_type, object_ref):
    """
    UserBusinessAccess stores the primary key of the business object, but callers
    usually hold its uuid (`['location.healthfacility', hf_uuid]`). Return every
    stored object_id the reference may designate.
    """
    object_ids = {str(object_ref)}
    model = content_type.model_class() if content_type else None
    if model is not None and any(f.name == "uuid" for f in model._meta.fields) \
            and model._meta.pk.name != "uuid":
        try:
            pk = model.objects.filter(uuid=object_ref).values_list("pk", flat=True).first()
            if pk is not None:
                object_ids.add(str(pk))
        except (ValidationError, ValueError, TypeError):
            # the reference is not a valid uuid for that model, the pk match is the only option
            pass
    return object_ids


def business_map_content_types(model_label, link_types):
    """
    The content types a business map is matched on: the one it names, or, when it names
    none, the models the credentials it demands are declared on - the registry
    (`core.uba_link_types`) being what knows them, so a caller only has to name the
    credential. `[None]` when neither says anything, the object reference and the
    credential being the whole demand then.
    """
    if model_label:
        content_type = resolve_business_content_type(model_label)
        return [content_type] if content_type is not None else []
    labels = []
    for code in link_types:
        link_type = get_uba_link_type(code)
        for model in (link_type.models if link_type else ()):
            if model not in labels:
                labels.append(model)
    if not labels:
        # a credential usable on any model is matched on the reference alone; a map
        # naming neither a model nor a credential demands nothing and matches nothing
        return [None] if link_types else []
    return [ct for ct in (resolve_business_content_type(label) for label in labels) if ct is not None]


def _is_perm(item):
    """A right: a numeric id, or a django `app_label.codename` name. A link type code
    is neither (`register_uba_link_type` refuses a '.' in a code)."""
    if isinstance(item, bool):
        return False
    if isinstance(item, int):
        return True
    text = str(item).strip()
    return text.isdigit() or "." in text


def _is_perm_list(value):
    """The deprecated third element: a list of rights."""
    if not isinstance(value, (list, tuple)) or not value:
        return False
    return all(_is_perm(item) for item in value)


def normalize_access_requirements(access_requirements):
    """
    Normalize the business map(s) passed to `has_perms`. Accepts a single map or a
    list of maps, a map being `[<model label>, <object reference>]` optionally followed
    by the link type(s) it demands: `['location.healthfacility', hf_uuid, 'ACCOUNTANT']`
    or `['location.healthfacility', hf_uuid, ['ACCOUNTANT', 'HF_CLAIM_ADMIN']]`.

    The model label may be None when the map demands a credential: the registry already
    says which models that credential is declared on, so `[None, hf_uuid, 'CLAIM_ADMIN']`
    asks the same question without the caller repeating the model.

    Deprecated form, kept for the callers of the first UBA version: a third element
    made of rights (`['policyholder.policyholder', ph_id, [150101]]`, numeric ids or
    django `app_label.codename` names) is read
    as "those rights, held globally, plus a link on the object", see
    `core.access.satisfies_access_requirement`.

    Returns a list of `BusinessMap`.
    """
    if not access_requirements:
        return []
    if not isinstance(access_requirements, (list, tuple)):
        logger.warning("Ignoring invalid access requirements %s", access_requirements)
        return []
    # a single map starts with its model label, a list of maps with a map
    if access_requirements[0] is None or isinstance(access_requirements[0], (str, ContentType)):
        access_requirements = [access_requirements]
    business_maps = []
    for business_map in access_requirements:
        if not business_map or not isinstance(business_map, (list, tuple)) or len(business_map) < 2:
            logger.warning("Ignoring invalid business map %s", business_map)
            continue
        third = business_map[2] if len(business_map) > 2 else None
        if _is_perm_list(third):
            business_maps.append(BusinessMap(business_map[0], business_map[1], [], list(third)))
        else:
            business_maps.append(BusinessMap(business_map[0], business_map[1], normalize_link_types(third), None))
    return business_maps


class UserBusinessAccess(OpenIMISBusinessModel):
    """
    Generic "this user is linked to that business object" association: the single
    table generalizing the dedicated ones (claim admin -> health facility,
    OfficerVillage, PolicyHolderUser, ...).

    `link_type` is the *credential* the user acts under on that object, a code
    registered through `core.uba_link_types` (not an openIMIS role). The same user may
    hold several credentials on one object, one row each.

    It does not carry any right: rights stay on RoleRight, the ones flagged
    `uba=True` being granted only on the instances the user has a link on.
    """
    user = models.ForeignKey(
        'core.User',
        on_delete=models.CASCADE,
        related_name='business_accesses'
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True,
        blank=True
    )
    object_id = models.CharField(
        max_length=36,
        null=True,
        blank=True
    )
    content_object = GenericForeignKey('content_type', 'object_id')
    link_type = models.CharField(
        max_length=36,
        null=False,
        blank=True
    )

    def __str__(self):
        return "%s -> %s[%s] (%s)" % (self.user, self.content_type, self.object_id, self.link_type)

    @property
    def model_label(self):
        return f"{self.content_type.app_label}.{self.content_type.model}" if self.content_type else None

    def clean(self):
        """Reject a link type that is not registered, or not declared for that model."""
        super().clean()
        if not is_valid_for(self.link_type, self.model_label):
            raise ValidationError({
                "link_type": f"'{self.link_type}' is not a UBA link type registered for "
                             f"{self.model_label or 'any model'}"
            })

    @classmethod
    def valid_q(cls, now=None, prefix=""):
        """Active links inside their validity window."""
        now = now or datetime.now()
        return Q(**{f"{prefix}active": True, f"{prefix}date_valid_from__lte": now}) & (
            Q(**{f"{prefix}date_valid_to__isnull": True}) | Q(**{f"{prefix}date_valid_to__gte": now})
        )

    @classmethod
    def filter_for_user(cls, user, content_type=None, object_ids=None, link_types=None, now=None):
        """
        Links of `user` that are active and within their validity window, optionally
        restricted to a content type, a set of object ids and a set of link types.

        The link only says which credential the user holds on the instance. Whether a
        right actually follows is answered by the rights bag, which is built from the
        roles the user holds *now*, so revoking a role still strips the right
        immediately.
        """
        from .user import InteractiveUser, User

        i_user = InteractiveUser.is_interactive_user(user)
        if i_user is None:
            # rights are carried by the interactive user, a link cannot grant anything without one
            return cls.objects.none()
        core_user = user if isinstance(user, User) else i_user.user
        if core_user is None:
            return cls.objects.none()
        queryset = cls.objects.filter(cls.valid_q(now), user_id=core_user.id)
        if content_type is not None:
            queryset = queryset.filter(content_type=content_type)
        if object_ids is not None:
            queryset = queryset.filter(object_id__in=[str(object_id) for object_id in object_ids])
        if link_types:
            queryset = queryset.filter(link_type__in=link_types)
        return queryset

    @classmethod
    def has_access(cls, user, business_maps, now=None):
        """
        Does `user` hold a valid link on one of the business objects of `business_maps`,
        under one of the link types the map demands ? A map naming no link type is
        satisfied by any credential on that instance, and a map naming no model is
        matched on the models its credentials are registered on.

        `business_maps` is the output of `normalize_access_requirements`.
        """
        for business_map in business_maps:
            model_label, object_ref, link_types = business_map[0], business_map[1], business_map[2]
            unknown = [code for code in link_types if not is_valid_for(code, model_label)]
            if unknown:
                logger.warning("Business map %s demands unregistered link type(s) %s", model_label, unknown)
            for content_type in business_map_content_types(model_label, link_types):
                object_ids = resolve_business_object_ids(content_type, object_ref)
                if cls.filter_for_user(user, content_type, object_ids, link_types, now=now).exists():
                    return True
        return False

    @classmethod
    def get_queryset(cls, queryset, user=None, *, validity=None, audits=None):
        """
        Row security: the links of everybody for a user holding the UBA query right,
        one's own links otherwise.
        """
        from core.apps import CoreConfig

        queryset = super().get_queryset(queryset, user, validity=validity, audits=audits)
        user = getattr(getattr(user, "context", None), "user", user)
        if user is None or getattr(user, "is_anonymous", True):
            return queryset.none()
        if user.has_perms(CoreConfig.gql_query_user_business_access_perms):
            return queryset
        return queryset.filter(user_id=user.id)

    class Meta:
        verbose_name = "User Business Access"
        verbose_name_plural = "User Business Accesses"
        indexes = [
            models.Index(fields=['content_type', 'object_id']),
            models.Index(fields=['user', 'content_type', 'object_id']),
            models.Index(fields=['user', 'link_type']),
            models.Index(fields=['link_type', 'object_id']),
        ]
