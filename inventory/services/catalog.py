"""Audited writes for categories, attribute definitions and part types (PLAN S5).

Every function runs in its own transaction, refuses a read-only actor first, re-reads the
rows it changes inside the transaction and tracks them before mutating.
"""

import hashlib
import math
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Q

from audit.recorder import audit_action
from inventory import attributes as attribute_rules
from inventory.models import (
    AttributeDefinition,
    Category,
    Checkout,
    KitItem,
    MaintenanceTask,
    PartType,
    TaskSupply,
)
from inventory.services.stock import HOLDING_STATUSES
from inventory.units import (
    MAX_QUANTITY,
    MAX_TOTAL,
    UNIT_LABELS,
    base_ratio,
    convert_price,
    unit_options,
)
from projects.models import Consumption, ProjectLine
from shopping.models import ShoppingTick


class CatalogError(Exception):
    """A catalog write was refused because of existing data."""


class LockedField(CatalogError):
    """The field can no longer change because stored data depends on it."""


class InUse(CatalogError):
    """The row cannot be deleted because other rows reference it."""


class InvalidMove(CatalogError):
    """A location move would break the tree."""


def _fresh[M: models.Model](obj: M) -> M:
    return type(obj)._base_manager.get(pk=obj.pk)


def _save(obj: models.Model) -> None:
    obj.full_clean()
    obj.save()


def _parts_with_value(category: Category, key: str) -> models.QuerySet[PartType]:
    return PartType.objects.filter(category=category, attributes__has_key=key)


def _clean_choices(type_: str, choices: list[str] | None) -> list[str]:
    raw = choices or []
    values = [c.strip() for c in raw if isinstance(c, str) and c.strip()]
    if len(values) != len(raw) or len(set(values)) != len(values):
        raise ValidationError({"choices": "choices must be unique, non-empty text"})
    if type_ == AttributeDefinition.Type.CHOICE and not values:
        raise ValidationError({"choices": "a choice attribute needs choices"})
    if type_ != AttributeDefinition.Type.CHOICE and values:
        raise ValidationError({"choices": "only choice attributes take choices"})
    return values


@transaction.atomic
def create_category(name: str, description: str = "") -> Category:
    with audit_action("category.create", name) as a:
        a.require_write()
        cat = Category(name=name, description=description)
        _save(cat)
        a.created(cat)
        return cat


@transaction.atomic
def update_category(
    cat: Category, name: str | None = None, description: str | None = None
) -> Category:
    with audit_action("category.update", cat.name) as a:
        a.require_write()
        cat = _fresh(cat)
        a.track(cat)
        if name is not None:
            cat.name = name
        if description is not None:
            cat.description = description
        _save(cat)
        return cat


@transaction.atomic
def delete_category(cat: Category) -> None:
    with audit_action("category.delete", cat.name) as a:
        a.require_write()
        cat = _fresh(cat)
        if cat.part_types.exists():
            raise InUse(f"Category {cat.name!r} still has part types.")
        for defn in cat.attribute_definitions.all():
            a.deleted(defn)
        a.deleted(cat)
        cat.delete()


@transaction.atomic
def add_attribute(
    category: Category,
    key: str,
    label: str,
    type: str,  # noqa: A002
    choices: list[str] | None = None,
    required: bool = False,
) -> AttributeDefinition:
    with audit_action("attribute.add", f"{category.name}: {key}") as a:
        a.require_write()
        category = _fresh(category)
        if category.attribute_definitions.filter(key=key).exists():
            raise ValidationError({"key": "Attribute with this key already exists."})
        # Values left behind by a deleted definition would come back with this one and may
        # not fit the new type, so the key stays retired until they are gone.
        if _parts_with_value(category, key).exists():
            raise LockedField(f"Parts still store a value for {key!r}.")
        last = category.attribute_definitions.aggregate(m=models.Max("position"))["m"]
        defn = AttributeDefinition(
            category=category,
            key=key,
            label=label,
            type=type,
            choices=_clean_choices(type, choices),
            required=required,
            position=0 if last is None else last + 1,
        )
        _save(defn)
        a.created(defn)
        return defn


@transaction.atomic
def update_attribute(
    defn: AttributeDefinition,
    label: str | None = None,
    choices: list[str] | None = None,
    required: bool | None = None,
    type: str | None = None,  # noqa: A002
) -> AttributeDefinition:
    """The key never changes. A type change, or dropping a choice a part stores, is locked."""
    with audit_action("attribute.update", f"{defn.category.name}: {defn.key}") as a:
        a.require_write()
        defn = _fresh(defn)
        a.track(defn)
        parts = _parts_with_value(defn.category, defn.key)
        if type is not None and type != defn.type and parts.exists():
            raise LockedField(f"Parts store a value for {defn.key!r}; type is locked.")
        if type is not None:
            defn.type = type
        if choices is not None or type is not None:
            base = defn.choices if choices is None else choices
            if choices is None and defn.type != AttributeDefinition.Type.CHOICE:
                base = []
            defn.choices = _clean_choices(defn.type, base)
        if choices is not None and defn.type == AttributeDefinition.Type.CHOICE:
            stored = {part.attributes[defn.key] for part in parts.only("attributes")}
            if stored - set(defn.choices):
                raise LockedField("A removed choice is still stored on a part.")
        if label is not None:
            defn.label = label
        if required is not None:
            defn.required = required
        _save(defn)
        return defn


@transaction.atomic
def delete_attribute(defn: AttributeDefinition) -> None:
    """Stored values stay in `PartType.attributes`, hidden.

    The retired key stays blocked for `add_attribute` while any part still stores a hidden
    value for it (accepted v1 limit).
    """
    with audit_action("attribute.delete", f"{defn.category.name}: {defn.key}") as a:
        a.require_write()
        defn = _fresh(defn)
        a.deleted(defn)
        defn.delete()


_PART_FIELDS = {
    "name",
    "unit",
    "mark",
    "tracked_individually",
    "attributes",
    "min_stock",
    "container",
    "container_size",
    "supplier_url",
    "price_micros",
    "notes",
    "is_tool",
}
_STOCK_LOCKED = ("unit", "tracked_individually")


def check_tool(part: PartType, *, unit: str, tracked_individually: bool) -> None:
    """Raise the first of `tool_problems`."""
    for problem in tool_problems(
        part, unit=unit, tracked_individually=tracked_individually
    ):
        raise CatalogError(problem)


def has_jobs(part: PartType) -> bool:
    return MaintenanceTask.objects.filter(stock_item__part_type=part).exists()


def check_no_jobs(part: PartType) -> None:
    """A part with maintenance jobs stays a tool."""
    if has_jobs(part):
        raise CatalogError(f"{part.name!r} has maintenance jobs, so it stays a tool.")


def has_tools_out(part: PartType) -> bool:
    return Checkout.objects.filter(
        stock_item__part_type=part, returned_at=None
    ).exists()


def check_nothing_out(part: PartType) -> None:
    """A part with units taken out stays a tool."""
    if has_tools_out(part):
        raise CatalogError(f"{part.name!r} has units taken out, so it stays a tool.")


def has_kit(part: PartType) -> bool:
    return KitItem.objects.filter(stock_item__part_type=part).exists()


def check_no_kit(part: PartType) -> None:
    """A part with a contents checklist stays a tool."""
    if has_kit(part):
        raise CatalogError(f"{part.name!r} has a contents list, so it stays a tool.")


def check_unit_unused(part: PartType) -> None:
    """Project lines and job supplies store amounts in base units of the part's unit."""
    if part.project_lines.exists():
        raise LockedField(f"{part.name!r} is on a project BOM, so its unit is locked.")
    if part.job_supplies.exists():
        raise LockedField(f"{part.name!r} is a job supply, so its unit is locked.")


@dataclass(frozen=True)
class UnitChange:
    """What a change to another unit of the same kind writes."""

    old: str
    new: str
    rows: list[tuple[models.Model, dict[str, int | None]]]  # as it is, new amounts
    part: dict[str, int | None]  # the part's new amounts and price
    was: tuple[int | None, ...]  # its pk, then its current amounts and price

    @property
    def token(self) -> str:
        """Differs as soon as the part or any figure, now or after, does."""
        figures = [
            (row._meta.label, row.pk, [(f, getattr(row, f), v) for f, v in new.items()])
            for row, new in self.rows
        ]
        return hashlib.sha256(
            repr(
                (self.old, self.new, self.was, figures, sorted(self.part.items()))
            ).encode()
        ).hexdigest()


def converts(part: PartType, unit: str) -> bool:
    """Whether changing `part` to `unit` converts its amounts."""
    return unit != part.unit and unit in dict(unit_options(part.unit))


def plan_unit_change(part: PartType, unit: str, **given: int | None) -> UnitChange:
    """The conversion of every amount stored in `part`'s unit; writes nothing. `given`
    holds a `min_stock` or `price_micros` already stated in the new unit.

    Claims (reserved, consumed) round down and supply rounds up, so what is held or used
    never exceeds what is there."""
    ratio = base_ratio(part.unit, unit)

    def up(value: int | None) -> int | None:
        return None if value is None else math.ceil(value * ratio)

    def down(value: int) -> int:
        return math.floor(value * ratio)

    rows: list[tuple[models.Model, dict[str, int | None]]] = []
    on_hand = reserved = 0
    for item in part.stock_items.select_related("location"):
        new = {
            "quantity": up(item.quantity),
            "initial_quantity": up(item.initial_quantity),
        }
        on_hand += new["quantity"]
        rows.append((item, new))
    for line in ProjectLine.objects.filter(part_type=part).select_related("project"):
        held, used = down(line.reserved), down(line.consumed)
        unheld = up(line.quantity - line.reserved - line.consumed)
        new = {
            "quantity": max(1, held + used + unheld),
            "reserved": held,
            "consumed": used,
        }
        if line.project.status in HOLDING_STATUSES:
            reserved += held
        rows.append((line, new))
    for row in (
        *Consumption.objects.filter(line__part_type=part),
        *TaskSupply.objects.filter(part=part).select_related("task__stock_item"),
    ):
        rows.append((row, {"quantity": up(row.quantity)}))

    price = part.price_micros
    if "price_micros" not in given and price is not None:
        price = convert_price(price, part.unit, unit)
        if part.price_micros and not price:
            raise CatalogError(f"The price per {UNIT_LABELS[unit]} would round to 0.")
    amounts = {
        "min_stock": up(part.min_stock),
        # Up, as the rows are, so a full container stays within the size.
        "container_size": up(part.container_size),
        "price_micros": price,
    } | given
    amounts |= {"on_hand": on_hand, "reserved": reserved}
    single = [v or 0 for _, new in rows for v in new.values()]
    single += [v or 0 for k, v in amounts.items() if k not in ("on_hand", "reserved")]
    if on_hand > MAX_TOTAL or max(single) > MAX_QUANTITY:
        raise CatalogError(f"The amounts are too large to hold in {UNIT_LABELS[unit]}.")
    was = (part.pk, part.min_stock, part.container_size, part.price_micros)
    return UnitChange(part.unit, unit, rows, amounts, was)


def tool_problems(
    part: PartType, *, unit: str, tracked_individually: bool
) -> list[str]:
    """The tool rules `part` (which may be unsaved) breaks with these field values."""
    problems = []
    if unit != PartType.Unit.COUNT:
        problems.append("A tool is counted in pcs.")
    if part.pk is None:
        return problems
    if part.project_lines.filter(project__status__in=HOLDING_STATUSES).exists():
        problems.append(f"{part.name!r} is on an open project, so it is not a tool.")
    if part.job_supplies.exists():
        problems.append(f"{part.name!r} is a job supply, so it is not a tool.")
    # A lot row would let a move merge two tools into one row.
    not_single = Q(quantity__gt=1) | Q(is_instance=False)
    if tracked_individually and part.stock_items.filter(not_single).exists():
        problems.append("Each individually tracked tool is its own stock row of 1.")
    return problems


def container_problems(part: PartType) -> list[str]:
    """The container rules `part` (which may be unsaved) breaks: each container is a
    tracked stock row whose amount is used up."""
    if part.container_size is None:
        return []
    problems = []
    if not part.tracked_individually:
        problems.append("A part with a container size is tracked individually.")
    if part.is_tool:
        problems.append("A tool has no container size.")
    over = Q(quantity__gt=F("initial_quantity"))
    if part.pk and part.stock_items.filter(over).exists():
        problems.append("A row holds more than a full one.")
    return problems


def check_container(part: PartType) -> None:
    """Raise the first of `container_problems`."""
    for problem in container_problems(part):
        raise CatalogError(problem)


@transaction.atomic
def create_part_type(
    category: Category,
    name: str,
    unit: str,
    attributes: dict,
    *,
    tracked_individually: bool = False,
    min_stock: int | None = None,
    supplier_url: str | None = None,
    price_micros: int | None = None,
    notes: str = "",
    mark: str = "",
    is_tool: bool = False,
    container: str = "",
    container_size: int | None = None,
) -> PartType:
    with audit_action("part.create", name) as a:
        a.require_write()
        category = _fresh(category)
        part = PartType(
            category=category,
            name=name,
            unit=unit,
            tracked_individually=tracked_individually,
            attributes=attribute_rules.validate(category, attributes),
            min_stock=min_stock,
            supplier_url=supplier_url or None,
            price_micros=price_micros,
            notes=notes,
            mark=mark,
            is_tool=is_tool,
            container=container,
            container_size=container_size,
        )
        if is_tool:
            check_tool(part, unit=unit, tracked_individually=tracked_individually)
        check_container(part)
        _save(part)
        a.created(part)
        return part


@transaction.atomic
def update_part_type(part: PartType, **fields: Any) -> PartType:
    """Update the given fields. `attributes` replaces the visible keys only: values stored
    under a deleted definition are kept, and sending such a key is rejected as unknown.

    Another unit of the same kind converts every stored amount (`plan_unit_change`); a
    `min_stock` or `price_micros` sent with it is already in the new unit."""
    with audit_action("part.update", part.name) as a:
        a.require_write()
        unknown = fields.keys() - _PART_FIELDS
        if unknown:
            raise TypeError(f"unknown part fields: {sorted(unknown)}")
        part = _fresh(part)
        a.track(part)
        unit = fields.get("unit", part.unit)
        converting = converts(part, unit)
        changes_lock = any(
            f in fields and fields[f] != getattr(part, f)
            for f in _STOCK_LOCKED
            if not (f == "unit" and converting)
        )
        if changes_lock and part.stock_items.exists():
            raise LockedField("Unit and tracking are locked once stock exists.")
        if unit != part.unit and not converting:
            check_unit_unused(part)
        if converting:
            stated = ("min_stock", "container_size", "price_micros")
            given = {k: fields[k] for k in stated if k in fields}
            change = plan_unit_change(part, unit, **given)
            for row, new in change.rows:
                a.track(row)
                for name, value in new.items():
                    setattr(row, name, value)
                row.save()
            fields |= change.part
        if unit != part.unit:  # a tick is an amount in the old unit
            ShoppingTick.objects.filter(part=part).delete()
        elif fields.get("container_size", part.container_size) != part.container_size:
            # "2 bottles" ticked is not "3 bottles" bought.
            ShoppingTick.objects.filter(part=part).delete()
        if "attributes" in fields:
            visible = {d.key for d in part.category.attribute_definitions.all()}
            hidden = {k: v for k, v in part.attributes.items() if k not in visible}
            cleaned = attribute_rules.validate(part.category, fields.pop("attributes"))
            part.attributes = {**hidden, **cleaned}
        if "supplier_url" in fields:
            fields["supplier_url"] = fields["supplier_url"] or None
        for name, value in fields.items():
            setattr(part, name, value)
        if part.is_tool:
            check_tool(
                part, unit=part.unit, tracked_individually=part.tracked_individually
            )
        else:
            check_no_jobs(part)
            check_nothing_out(part)
            check_no_kit(part)
        check_container(part)
        _save(part)
        return part


@transaction.atomic
def delete_part_type(part: PartType) -> None:
    with audit_action("part.delete", part.name) as a:
        a.require_write()
        part = _fresh(part)
        if part.stock_items.exists():
            raise InUse(f"{part.name!r} has stock rows.")
        if part.project_lines.exists():
            raise InUse(f"{part.name!r} is on a project BOM.")
        if part.job_supplies.exists():
            raise InUse(f"{part.name!r} is a supply for a maintenance job.")
        if part.photos.filter(removed_at__isnull=True).exists():
            raise InUse(f"{part.name!r} has photos; remove them first.")
        for photo in part.photos.all():  # soft-removed rows cascade with the part
            a.deleted(photo)
        a.deleted(part)
        part.delete()
