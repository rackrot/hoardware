"""Inventory schema (PLAN 2.2).

Quantities are integers in base units (see units.py). The cached PartType
counters are maintained only by services; the CHECK constraints are the backstop.
"""

import base64
import secrets

from django.core.validators import MaxValueValidator, URLValidator
from django.db import models, transaction
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone

from .units import MAX_QUANTITY, MAX_TOTAL, UNIT_CHOICES, UNIT_LABELS


def make_code(prefix: str) -> str:
    """Label code: prefix letter plus 8 crypto-random base32 characters (5 bytes = 40 bits)."""
    return prefix + base64.b32encode(secrets.token_bytes(5)).decode()


def new_part_code() -> str:
    return make_code("P")


def new_location_code() -> str:
    return make_code("L")


def new_stock_code() -> str:
    return make_code("I")


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Category(TimeStampedModel):
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)

    class Meta:
        verbose_name_plural = "categories"
        ordering = [Lower("name")]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="category_name_ci_unique",
                violation_error_message="A category with this name already exists.",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class AttributeDefinition(TimeStampedModel):
    class Type(models.TextChoices):
        TEXT = "text"
        INTEGER = "integer"
        DECIMAL = "decimal"
        CHOICE = "choice"
        BOOL = "bool"

    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, related_name="attribute_definitions"
    )
    key = models.SlugField(
        max_length=50
    )  # immutable after create (enforced by the catalog service)
    label = models.CharField(max_length=100)
    type = models.CharField(max_length=10, choices=Type)
    choices = models.JSONField(
        default=list, blank=True
    )  # list of strings, only for type=choice
    required = models.BooleanField(default=False)
    position = models.IntegerField(default=0)

    class Meta:
        ordering = ["category", "position", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["category", "key"], name="attrdef_category_key_unique"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.category}: {self.label}"


class PartType(TimeStampedModel):
    class Unit(models.TextChoices):
        """The units code names; `UNIT_CHOICES` has them all."""

        COUNT = "count"
        GRAM = "g"
        METER = "m"

    class Mark(models.TextChoices):
        """The icon shown where a part has no photo (sprite symbol `i-part-<value>`)."""

        BOLT = "bolt"
        NUT = "nut"
        WASHER = "washer"
        SCREW = "screw"
        BEARING = "bearing"
        EXTRUSION = "extrusion"
        SPOOL = "spool", "Spool (filament)"
        FUSE = "fuse"
        TIE = "tie", "Cable tie"
        WIRE = "wire"
        SHEET = "sheet"
        CASTER = "caster"

    category = models.ForeignKey(
        Category, on_delete=models.PROTECT, related_name="part_types"
    )
    name = models.CharField(max_length=200)
    unit = models.CharField(max_length=5, choices=UNIT_CHOICES)
    mark = models.CharField(max_length=10, choices=Mark, blank=True)
    tracked_individually = models.BooleanField(
        default=False
    )  # locked once stock exists
    is_tool = models.BooleanField(default=False)  # kept, not used up
    attributes = models.JSONField(default=dict, blank=True)
    min_stock = models.BigIntegerField(null=True, blank=True)
    container = models.CharField(max_length=50, blank=True)  # its name, e.g. "bottle"
    # What a full one holds, in base units. Set: each container is one tracked stock row.
    container_size = models.BigIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True)
    supplier_url = models.URLField(  # noqa: DJ001 (plan: null means no URL)
        max_length=500,
        null=True,
        blank=True,
        validators=[URLValidator(schemes=["http", "https"])],
    )
    # Price per one display unit (1 piece, 1 g or 1 m) in millionths of HOARDWARE_CURRENCY.
    price_micros = models.BigIntegerField(null=True, blank=True)
    on_hand = models.BigIntegerField(default=0)
    reserved = models.BigIntegerField(default=0)
    code = models.CharField(
        max_length=9, unique=True, default=new_part_code, editable=False
    )

    class Meta:
        ordering = [Lower("name"), "id"]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                "category",
                name="parttype_category_name_ci_unique",
                violation_error_message="This category already has a part with this name.",
            ),
            models.CheckConstraint(
                condition=Q(on_hand__gte=0), name="parttype_on_hand_gte_0"
            ),
            models.CheckConstraint(
                condition=Q(reserved__gte=0), name="parttype_reserved_gte_0"
            ),
            models.CheckConstraint(
                condition=Q(reserved__lte=models.F("on_hand")),
                name="parttype_reserved_lte_on_hand",
            ),
            models.CheckConstraint(
                condition=Q(on_hand__lte=MAX_TOTAL),
                name="parttype_on_hand_lte_max_total",
            ),
            models.CheckConstraint(
                condition=Q(min_stock__isnull=True)
                | Q(min_stock__gte=0, min_stock__lte=MAX_QUANTITY),
                name="parttype_min_stock_null_or_between_0_and_max",
            ),
            models.CheckConstraint(
                condition=Q(container_size__isnull=True)
                | Q(container_size__gte=1, container_size__lte=MAX_QUANTITY),
                name="parttype_container_size_null_or_between_1_and_max",
            ),
            models.CheckConstraint(
                condition=Q(price_micros__isnull=True)
                | Q(price_micros__gte=0, price_micros__lte=MAX_QUANTITY),
                name="parttype_price_micros_null_or_between_0_and_max",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def unit_label(self) -> str:
        return UNIT_LABELS[self.unit]

    def container_word(self, count: int) -> str:
        """What the part's containers are called, for `count` of them."""
        name = self.container or "container"
        if count == 1:
            return name
        return name + ("es" if name.endswith(("s", "x", "ch", "sh")) else "s")

    @property
    def icon(self) -> str:
        """Sprite symbol for a part without a photo."""
        if self.mark:
            return f"part-{self.mark}"
        return "wrench" if self.is_tool else "package"

    @property
    def has_photo(self) -> bool:
        """Any live photo. Prefetch "photos" when asking for many parts."""
        return any(photo.removed_at is None for photo in self.photos.all())


class PartPhoto(models.Model):
    """Photo of a part type (PLAN 2.7). File names are set by the photo service."""

    part_type = models.ForeignKey(
        PartType, on_delete=models.CASCADE, related_name="photos"
    )
    file = models.FileField()
    thumb = models.FileField()
    sha256 = models.CharField(max_length=64)
    bytes = models.PositiveBigIntegerField()
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    caption = models.CharField(max_length=200, blank=True)
    position = models.IntegerField(default=0)
    is_primary = models.BooleanField(default=False)
    removed_at = models.DateTimeField(null=True, blank=True)  # soft delete
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["part_type", "position", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["part_type"],
                condition=Q(is_primary=True, removed_at__isnull=True),
                name="partphoto_one_live_primary",
            ),
            models.UniqueConstraint(
                fields=["part_type", "sha256"],
                condition=Q(removed_at__isnull=True),
                name="partphoto_live_sha256_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"photo {self.pk} of part {self.part_type_id}"


class Location(TimeStampedModel):
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="children"
    )
    name = models.CharField(max_length=100)
    # Materialized "/<id>/<id>/"; set in save() once the id exists. Moves rewrite the subtree in the locations service.
    path = models.CharField(max_length=255, blank=True, editable=False)
    code = models.CharField(
        max_length=9, unique=True, default=new_location_code, editable=False
    )

    class Meta:
        ordering = ["path", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["parent", "name"], name="location_parent_name_unique"
            ),
            models.UniqueConstraint(
                fields=["name"],
                condition=Q(parent__isnull=True),
                name="location_root_name_unique",
                violation_error_message="A top-level location with this name already exists.",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs) -> None:
        with transaction.atomic():
            super().save(*args, **kwargs)
            if not self.path:
                self.path = f"{self.parent.path if self.parent_id else '/'}{self.pk}/"
                type(self).objects.filter(pk=self.pk).update(path=self.path)


class StockItem(TimeStampedModel):
    class Condition(models.TextChoices):
        """How usable an individually tracked tool is."""

        OK = "ok", "OK"
        NEEDS_REPAIR = "needs_repair", "Needs repair"
        BROKEN = "broken", "Broken"

    part_type = models.ForeignKey(
        PartType, on_delete=models.PROTECT, related_name="stock_items"
    )
    location = models.ForeignKey(
        Location, on_delete=models.PROTECT, related_name="stock_items"
    )
    quantity = models.BigIntegerField()  # remaining amount, base units
    initial_quantity = models.BigIntegerField(
        null=True, blank=True
    )  # instances: the full spool
    label = models.TextField(blank=True)  # free text: serial or note
    is_instance = models.BooleanField(
        default=False, editable=False
    )  # copied from the part on create
    condition = models.CharField(max_length=12, choices=Condition, default=Condition.OK)
    code = models.CharField(
        max_length=9, unique=True, default=new_stock_code, editable=False
    )

    class Meta:
        ordering = ["part_type", "location", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gte=0), name="stockitem_quantity_gte_0"
            ),
            models.CheckConstraint(
                condition=Q(quantity__lte=MAX_QUANTITY),
                name="stockitem_quantity_lte_max",
            ),
            models.CheckConstraint(
                condition=Q(initial_quantity__isnull=True)
                | Q(initial_quantity__gte=0, initial_quantity__lte=MAX_QUANTITY),
                name="stockitem_initial_quantity_null_or_between_0_and_max",
            ),
            models.UniqueConstraint(
                fields=["part_type", "location"],
                condition=Q(is_instance=False),
                name="stockitem_one_lot_per_part_location",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.part_type} @ {self.location}"


class Checkout(models.Model):
    """Units of a tool that are out, for a project or with a named person. A returned one
    keeps `returned_at`; on an open one `quantity` is what is still out."""

    stock_item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="checkouts"
    )
    quantity = models.BigIntegerField()
    project = models.ForeignKey(
        "projects.Project",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="checkouts",
    )
    holder = models.CharField(max_length=200, blank=True)
    taken_at = models.DateTimeField(default=timezone.now)
    returned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["taken_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gt=0, quantity__lte=MAX_QUANTITY),
                name="checkout_quantity_between_1_and_max",
            ),
            models.CheckConstraint(
                condition=Q(project__isnull=False, holder="")
                | (Q(project__isnull=True) & ~Q(holder="")),
                name="checkout_project_or_holder",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.quantity} of stock item {self.stock_item_id} out"


class KitItem(models.Model):
    """One line of a tool kit's contents checklist: what belongs in it and how many of
    them are missing. Not stock."""

    stock_item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="kit_items"
    )
    name = models.CharField(max_length=200)
    quantity = models.BigIntegerField()
    missing = models.BigIntegerField(default=0)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gt=0, quantity__lte=MAX_QUANTITY),
                name="kititem_quantity_between_1_and_max",
            ),
            models.CheckConstraint(
                condition=Q(missing__gte=0, missing__lte=F("quantity")),
                name="kititem_missing_between_0_and_quantity",
            ),
            models.UniqueConstraint(
                Lower("name"), "stock_item", name="kititem_name_once_per_kit"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.quantity} x {self.name}"


class MaintenanceTask(TimeStampedModel):
    """A maintenance job on one individually tracked tool: every N days, one date, or
    no date."""

    stock_item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="tasks"
    )
    name = models.CharField(max_length=200)
    every_days = models.PositiveIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(36500)]
    )
    due_on = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    finished = models.BooleanField(default=False)  # a dated one-off job that was done

    class Meta:
        ordering = [Lower("name"), "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(every_days__isnull=True) | Q(every_days__gt=0),
                name="maintenancetask_every_days_null_or_positive",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_due(self) -> bool:
        """Due today or earlier, on a tool that is still there."""
        return (
            not self.finished
            and self.due_on is not None
            and self.due_on <= timezone.localdate()
            and self.stock_item.quantity > 0
        )


class TaskSupply(models.Model):
    """What one run of a job uses up."""

    task = models.ForeignKey(
        MaintenanceTask, on_delete=models.CASCADE, related_name="supplies"
    )
    part = models.ForeignKey(
        PartType, on_delete=models.PROTECT, related_name="job_supplies"
    )
    quantity = models.BigIntegerField()  # base units

    class Meta:
        ordering = ["task", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["task", "part"], name="tasksupply_task_part_unique"
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0, quantity__lte=MAX_QUANTITY),
                name="tasksupply_quantity_between_1_and_max",
            ),
        ]

    def __str__(self) -> str:
        return f"part {self.part_id} for job {self.task_id}"


class MaintenanceLog(models.Model):
    task = models.ForeignKey(
        MaintenanceTask, on_delete=models.CASCADE, related_name="logs"
    )
    done_on = models.DateField()
    note = models.CharField(max_length=200, blank=True)
    used = models.TextField(blank=True)  # what was taken, as text for the history

    class Meta:
        ordering = ["-done_on", "-id"]

    def __str__(self) -> str:
        return f"job {self.task_id} done {self.done_on}"
