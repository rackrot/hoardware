"""Projects, bill of materials and consumption (PLAN 2.2, 2.4, 2.5)."""

from django.db import models
from django.db.models import F, Q

from inventory.models import PartType, StockItem, TimeStampedModel
from inventory.units import MAX_QUANTITY

STATUSES = ["planned", "active", "done", "cancelled"]


class Project(TimeStampedModel):
    class Status(models.TextChoices):
        PLANNED, ACTIVE, DONE, CANCELLED = STATUSES

    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status, default=Status.PLANNED)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=STATUSES), name="project_status_valid"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class ProjectLine(TimeStampedModel):
    """BOM line. `reserved` is the hold, `consumed` what a completed project drew down."""

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="lines")
    part_type = models.ForeignKey(
        PartType, on_delete=models.PROTECT, related_name="project_lines"
    )
    quantity = models.BigIntegerField()  # needed, base units
    reserved = models.BigIntegerField(default=0)
    consumed = models.BigIntegerField(default=0)

    class Meta:
        ordering = ["project", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "part_type"], name="projectline_project_part_unique"
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0, quantity__lte=MAX_QUANTITY),
                name="projectline_quantity_between_1_and_max",
            ),
            models.CheckConstraint(
                condition=Q(reserved__gte=0), name="projectline_reserved_gte_0"
            ),
            models.CheckConstraint(
                condition=Q(consumed__gte=0), name="projectline_consumed_gte_0"
            ),
            models.CheckConstraint(
                condition=Q(reserved__lte=F("quantity")),
                name="projectline_reserved_lte_quantity",
            ),
            models.CheckConstraint(
                condition=Q(reserved__lte=F("quantity") - F("consumed")),
                name="projectline_reserved_plus_consumed_lte_quantity",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.project}: {self.part_type}"


class Consumption(TimeStampedModel):
    """Which physical stock item was drawn down for a line when its project completed."""

    line = models.ForeignKey(
        ProjectLine, on_delete=models.CASCADE, related_name="consumptions"
    )
    stock_item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="consumptions"
    )
    quantity = models.BigIntegerField()

    class Meta:
        ordering = ["line", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gt=0, quantity__lte=MAX_QUANTITY),
                name="consumption_quantity_between_1_and_max",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.line}: {self.quantity}"
