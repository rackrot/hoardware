"""Stock service: the only code that changes `StockItem.quantity` and `PartType.on_hand`
(apart from a unit change, which the catalog service rewrites in the new unit).

Every public function is one short `transaction.atomic()` that takes the database write lock
at BEGIN (SQLite IMMEDIATE mode or config/postgresql, PLAN 2.4), re-reads the rows it works on, and changes counters
with single `UPDATE ... F()` statements. The CHECK constraints are the backstop: an
`IntegrityError` from a guarded update is mapped to a `StockError`.
"""

from collections.abc import Callable

from django.db import IntegrityError, transaction
from django.db.models import F, QuerySet, Sum

from audit.recorder import AuditAction, audit_action
from inventory.models import Checkout, Location, PartType, StockItem
from inventory.units import MAX_QUANTITY, format_amount, format_quantity
from projects.models import Project, ProjectLine
from shopping.models import ShoppingTick

HOLDING_STATUSES = [Project.Status.PLANNED, Project.Status.ACTIVE]
MAX_CONTAINERS = 100  # bounds one write


class StockError(Exception):
    """A stock change was refused; nothing was written."""


class InsufficientStock(StockError):
    pass


class ReservedStock(StockError):
    pass


def available(part: PartType) -> int:
    """`on_hand - reserved`, read from the database (not from a possibly stale instance)."""
    on_hand, reserved = PartType.objects.values_list("on_hand", "reserved").get(
        pk=part.pk
    )
    return on_hand - reserved


def recompute(part: PartType) -> tuple[int, int]:
    """`(on_hand, reserved)` derived from the rows, for comparing with the cached counters."""
    on_hand = StockItem.objects.filter(part_type=part).aggregate(s=Sum("quantity"))["s"]
    reserved = ProjectLine.objects.filter(
        part_type=part, project__status__in=HOLDING_STATUSES
    ).aggregate(s=Sum("reserved"))["s"]
    return on_hand or 0, reserved or 0


def _check_tool_row(part: PartType, quantity: int) -> None:
    """An individually tracked tool row is one physical item: it holds 0 or 1."""
    if part.is_tool and part.tracked_individually and quantity > 1:
        raise StockError(f"{part.name}: each tool is its own stock row of 1")


def _check_full(part: PartType, quantity: int, full: int) -> None:
    if quantity > full:
        raise StockError(
            f"{part.name}: {format_amount(quantity, part.unit)} is more "
            f"than a full one holds ({format_amount(full, part.unit)})"
        )


def check_not_overfull(part: PartType, item: StockItem, new: int) -> None:
    """A container is never topped up past its full amount."""
    full = item.initial_quantity
    if part.container_size is not None and full is not None and new > item.quantity:
        _check_full(part, new, full)


def out_quantity(item_id: int) -> int:
    """How many units of this stock row are taken out."""
    taken = Checkout.objects.filter(stock_item_id=item_id, returned_at=None)
    return taken.aggregate(s=Sum("quantity"))["s"] or 0


def check_not_out(item: StockItem, remaining: int) -> None:
    """A row never holds less than what is out of it."""
    out = out_quantity(item.pk)
    if 0 <= remaining < out:
        raise StockError(f"{out} of these are out, so return them first")


def _require_int(value: int, name: str, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise StockError(f"{name} must be an integer in base units")
    if not minimum <= value <= MAX_QUANTITY:
        raise StockError(f"{name} must be between {minimum} and {MAX_QUANTITY}")


def _guarded_update(
    queryset: QuerySet, error: Callable[[], StockError], **values: object
) -> None:
    """Run one UPDATE; a CHECK violation rolls back to a savepoint and raises `error()`."""
    try:
        with transaction.atomic():
            queryset.update(**values)
    except IntegrityError:
        raise error() from None


def _add_to_item(item_id: int, delta: int) -> None:
    def refused() -> StockError:
        if delta < 0:
            return InsufficientStock("not enough stock in that lot")
        return StockError("a stock row cannot hold more than the maximum quantity")

    _guarded_update(
        StockItem.objects.filter(pk=item_id), refused, quantity=F("quantity") + delta
    )


def holders(part: PartType) -> str:
    """Which projects hold some of `part`, and how much each."""
    lines = ProjectLine.objects.filter(
        part_type=part, reserved__gt=0, project__status__in=HOLDING_STATUSES
    ).select_related("project")
    return ", ".join(
        f"{line.project.name} ({format_quantity(line.reserved, part.unit)})"
        for line in lines
    )


def _add_to_part(part: PartType, delta: int) -> None:
    def refused() -> StockError:
        if delta > 0:
            return StockError("total stock for this part would exceed the maximum")
        return ReservedStock(
            f"{part.name}: cannot remove {format_quantity(-delta, part.unit)}; "
            f"reserved by {holders(part) or 'projects'}"
        )

    _guarded_update(
        PartType.objects.filter(pk=part.pk), refused, on_hand=F("on_hand") + delta
    )
    if delta > 0:  # stock arrived, so its shopping tick is spent
        ShoppingTick.objects.filter(part_id=part.pk).delete()


def _lot(part_id: int, location_id: int) -> StockItem | None:
    return StockItem.objects.filter(
        part_type_id=part_id, location_id=location_id, is_instance=False
    ).first()


def _add_label(item: StockItem, label: str) -> None:
    """Keep the serial or note of stock joining a lot, next to the notes already there."""
    if label and label not in item.label.split("; "):
        item.label = f"{item.label}; {label}" if item.label else label
        item.save(update_fields=["label", "updated_at"])


def _fresh_part(a: AuditAction, part_id: int) -> PartType:
    part = PartType.objects.get(pk=part_id)
    a.track(part)
    return part


def receive(
    part: PartType,
    location: Location,
    quantity: int,
    *,
    label: str = "",
    initial_quantity: int | None = None,
    use_container_size: bool = True,
) -> StockItem:
    """Add stock. Bulk parts merge into the one lot per location; tracked parts get a new
    instance row. `label` is added to the lot's existing notes; `initial_quantity` applies
    only to tracked parts. Where it is None on a part with a container size, the row's
    full amount is that size and `quantity` may not exceed it, unless
    `use_container_size` is False (the row then has no full amount)."""
    with transaction.atomic(), audit_action("stock.receive") as a:
        a.require_write()
        _require_int(quantity, "quantity", minimum=1)
        if initial_quantity is not None:
            _require_int(initial_quantity, "initial_quantity", minimum=0)
        part = _fresh_part(a, part.pk)
        location = Location.objects.get(pk=location.pk)
        a.summary = f"Received {format_amount(quantity, part.unit)} of {part.name}"
        _check_tool_row(part, quantity)
        if part.tracked_individually:
            size = part.container_size
            if initial_quantity is None and use_container_size:
                initial_quantity = size
            if size is not None and initial_quantity is not None:
                _check_full(part, quantity, initial_quantity)
            item = StockItem.objects.create(
                part_type=part,
                location_id=location.pk,
                quantity=quantity,
                initial_quantity=initial_quantity,
                label=label,
                is_instance=True,
            )
            a.created(item)
        else:
            if initial_quantity is not None:
                raise StockError("initial_quantity only applies to tracked parts")
            item = _lot(part.pk, location.pk)
            if item is None:
                item = StockItem.objects.create(
                    part_type=part,
                    location_id=location.pk,
                    quantity=quantity,
                    label=label,
                )
                a.created(item)
            else:
                a.track(item)
                _add_label(item, label)
                _add_to_item(item.pk, quantity)
        _add_to_part(part, quantity)
        item.refresh_from_db()
        return item


def receive_containers(
    part: PartType,
    location: Location,
    count: int,
    *,
    size: int | None = None,
    label: str = "",
) -> list[StockItem]:
    """Add `count` full containers, each its own row, as one audited action. `size` is
    what each holds (default: the part's container size)."""
    with transaction.atomic(), audit_action("stock.receive") as a:
        a.require_write()
        if type(count) is not int or not 1 <= count <= MAX_CONTAINERS:
            raise StockError(f"count must be between 1 and {MAX_CONTAINERS}")
        part = PartType.objects.get(pk=part.pk)
        if part.container_size is None:
            raise StockError(f"{part.name}: it has no container size")
        size = part.container_size if size is None else size
        items = [
            receive(part, location, size, label=label, initial_quantity=size)
            for _ in range(count)
        ]
        # After the loop: each nested receive wrote its own summary on this action.
        a.summary = (
            f"Received {count} x {format_amount(size, part.unit)} of {part.name}"
        )
        return items


def adjust(item: StockItem, delta: int, *, reason: str = "") -> StockItem:
    """Change a row's quantity by `delta` (nonzero). Refused if the row would go negative
    (`InsufficientStock`) or the part's stock would drop below what projects hold
    (`ReservedStock`)."""
    with transaction.atomic(), audit_action("stock.adjust") as a:
        a.require_write()
        if isinstance(delta, bool) or not isinstance(delta, int) or delta == 0:
            raise StockError("delta must be a nonzero integer in base units")
        if abs(delta) > MAX_QUANTITY:
            raise StockError(f"delta must not exceed {MAX_QUANTITY} in size")
        item = StockItem.objects.get(pk=item.pk)
        part = _fresh_part(a, item.part_type_id)
        _check_tool_row(part, item.quantity + delta)
        check_not_overfull(part, item, item.quantity + delta)
        if delta < 0:
            check_not_out(item, item.quantity + delta)
        a.track(item)
        verb = "Received" if delta > 0 else "Used"
        a.summary = f"{verb} {format_amount(abs(delta), part.unit)} of {part.name}" + (
            f": {reason}" if reason else ""
        )
        _add_to_item(
            item.pk, delta
        )  # first, so a negative lot reports InsufficientStock
        _add_to_part(part, delta)
        item.refresh_from_db()
        return item


def set_quantity(item: StockItem, new: int, *, reason: str = "") -> StockItem:
    """Set a row's quantity (a recount). Same refusals and audit action as `adjust`."""
    with transaction.atomic(), audit_action("stock.adjust") as a:
        a.require_write()
        _require_int(new, "quantity", minimum=0)
        item = StockItem.objects.get(pk=item.pk)
        if new == item.quantity:
            return item
        item = adjust(item, new - item.quantity, reason=reason)
        part = item.part_type
        a.summary = f"Counted {format_amount(new, part.unit)} of {part.name}" + (
            f": {reason}" if reason else ""
        )
        return item


def move(
    item: StockItem, to_location: Location, quantity: int | None = None
) -> StockItem:
    """Move stock to another location without changing `on_hand`.

    An instance moves whole. A lot moves `quantity` (default all) into the destination lot,
    created if missing; the source row stays at its remainder. The serial or note goes
    with the stock. Returns the row now holding the moved stock.
    """
    with transaction.atomic(), audit_action("stock.move") as a:
        a.require_write()
        item = StockItem.objects.select_related("part_type", "location").get(pk=item.pk)
        part = item.part_type
        if item.is_instance:
            if quantity is not None and quantity != item.quantity:
                raise StockError("a tracked item moves whole")
            quantity = item.quantity
        elif quantity is None:
            quantity = item.quantity
        _require_int(quantity, "quantity", minimum=0 if item.is_instance else 1)
        if quantity > item.quantity:
            raise InsufficientStock("not enough stock in that lot")
        to_location = Location.objects.get(pk=to_location.pk)
        if item.location_id == to_location.pk:
            return item
        a.summary = (
            f"Moved {format_amount(quantity, part.unit)} of {part.name} "
            f"from {item.location.name} to {to_location.name}"
        )
        a.track(item)
        if item.is_instance:
            item.location = to_location
            item.save(update_fields=["location", "updated_at"])
            return item
        check_not_out(item, item.quantity - quantity)
        destination = _lot(part.pk, to_location.pk)
        if destination is None:
            destination = StockItem.objects.create(
                part_type=part,
                location=to_location,
                quantity=quantity,
                label=item.label,
            )
            a.created(destination)
        else:
            a.track(destination)
            _add_label(destination, item.label)
            _add_to_item(destination.pk, quantity)
        if quantity == item.quantity and item.label:  # the note left with the stock
            item.label = ""
            item.save(update_fields=["label", "updated_at"])
        _add_to_item(item.pk, -quantity)
        destination.refresh_from_db()
        return destination
