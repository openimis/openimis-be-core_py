import uuid

from django.db import models
from django.db.models import Q
from django.utils.timezone import now

from core.models.row_security import RowSecurityMixin


class Notification(RowSecurityMixin, models.Model):
    """A durable inbox entry, private to its recipient."""

    class Severity(models.TextChoices):
        INFO = "INFO", "Info"
        SUCCESS = "SUCCESS", "Success"
        WARNING = "WARNING", "Warning"
        ERROR = "ERROR", "Error"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(
        "core.User", on_delete=models.CASCADE, related_name="notifications"
    )
    type = models.CharField(max_length=100)
    severity = models.CharField(
        max_length=10, choices=Severity.choices, default=Severity.INFO
    )
    title_key = models.CharField(max_length=255)
    message_key = models.CharField(max_length=255)
    message_params = models.JSONField(default=dict, blank=True)
    entity_type = models.CharField(max_length=255, blank=True, null=True)
    entity_id = models.CharField(max_length=255, blank=True, null=True)
    idempotency_key = models.CharField(max_length=255, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(blank=True, null=True)
    expires_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ("created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("recipient", "idempotency_key"),
                condition=models.Q(idempotency_key__isnull=False),
                name="core_notification_recipient_idempotency",
            )
        ]
        indexes = [
            models.Index(
                fields=("recipient", "read_at"),
                name="core_notif_recipient_read",
            ),
            models.Index(
                fields=("recipient", "created_at"),
                name="core_notif_recipient_created",
            ),
        ]

    @classmethod
    def get_queryset(cls, queryset, user=None):
        """The recipient's own, unexpired notifications; nothing for anyone else.

        Declared on the model so that every API applies the same rule, not only
        the GraphQL type (see core.models.row_security).
        """
        if queryset is None:
            queryset = cls._default_manager.all()
        user = cls.scoping_user(user)
        if user is None or getattr(user, "is_anonymous", True):
            return queryset.none()
        return queryset.filter(recipient=user).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now())
        )
