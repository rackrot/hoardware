"""Audit log: one event per user-visible action, one change per touched row (docs/PLAN.md 2.2)."""

from django.conf import settings
from django.db import models
from django.utils import timezone


class AuditEvent(models.Model):
    class Source(models.TextChoices):
        WEB = "web"
        MCP = "mcp"
        IMPORT = "import"
        SYSTEM = "system"

    at = models.DateTimeField(default=timezone.now)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    username = models.CharField(max_length=150, blank=True)
    # Plain fields, not an FK, so deleting a token never touches history.
    token_id = models.BigIntegerField(null=True)
    token_name = models.CharField(max_length=200, blank=True)
    source = models.CharField(max_length=10, choices=Source)
    action = models.CharField(max_length=100)
    # Set by an MCP write that may be retried; blank otherwise (mcp_endpoint.tools.common).
    request_id = models.CharField(max_length=64, blank=True)
    request_hash = models.CharField(max_length=64, blank=True)
    summary = models.TextField(blank=True)
    undoes = models.ForeignKey(
        "self", null=True, on_delete=models.SET_NULL, related_name="undo_events"
    )
    undone_at = models.DateTimeField(null=True)
    undone_by = models.ForeignKey(
        "self", null=True, on_delete=models.SET_NULL, related_name="undone_events"
    )

    class Meta:
        ordering = ["-at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["token_id", "request_id"],
                condition=~models.Q(request_id=""),
                name="audit_event_token_request_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"{self.action} by {self.username or 'system'}"


class AuditChange(models.Model):
    class Op(models.TextChoices):
        CREATE = "create"
        UPDATE = "update"
        DELETE = "delete"

    event = models.ForeignKey(
        AuditEvent, on_delete=models.CASCADE, related_name="changes"
    )
    seq = models.PositiveIntegerField()
    model = models.CharField(max_length=100)
    object_id = models.CharField(max_length=64)
    op = models.CharField(max_length=10, choices=Op)
    before = models.JSONField(null=True)
    after = models.JSONField(null=True)

    class Meta:
        ordering = ["event_id", "seq"]
        constraints = [
            models.UniqueConstraint(
                fields=["event", "seq"], name="audit_change_event_seq_uniq"
            )
        ]
        indexes = [models.Index(fields=["model", "object_id"])]

    def __str__(self) -> str:
        return f"{self.op} {self.model}#{self.object_id}"
