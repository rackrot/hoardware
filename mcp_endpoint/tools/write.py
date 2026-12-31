"""Write tools: thin wrappers over the audited services.

Each call that touches several services runs them inside one `audit_action`, so it leaves
one audit event carrying the token and user. Writes apply immediately. Undo is deliberately
not exposed here (it is a human action in the web audit log).
"""

import datetime
from typing import Annotated, Any, Literal

from django import forms
from django.db import transaction
from django.utils import timezone
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from audit.models import AuditEvent
from audit.recorder import audit_action
from inventory.csvio import MAX_CELL_CHARS, parse_price
from inventory.models import (
    AttributeDefinition,
    Category,
    Checkout,
    Location,
    MaintenanceTask,
    PartType,
    StockItem,
)
from inventory.services import catalog, stock, tools
from inventory.units import UNITS, format_amount
from mcp_endpoint.serializers import (
    checkout_dict,
    job_dict,
    part_dict,
    qty,
    stock_item_dict,
)
from mcp_endpoint.tools.common import (
    Id,
    Quantity,
    Reason,
    RequestId,
    clean_name,
    get_row,
    once,
    parse_qty,
    tool,
)
from mcp_endpoint.tools.read import CHECKOUTS, JOBS, project_detail
from projects.models import Project, ProjectLine
from projects.services import projects as project_service
from projects.services import reservations

PartName = Annotated[str, Field(max_length=200)]
# The limits the part form sets and the models do not.
Notes = Annotated[str, Field(max_length=MAX_CELL_CHARS)]
ContainerName = Annotated[str, Field(max_length=50)]
SupplierUrl = Annotated[str, Field(max_length=500)]
Mark = Literal[("", *PartType.Mark.values)]
_MAX_ATTRIBUTE_TEXT = 200


def price_micros(value: str | int) -> int | None:
    """A price per unit as stored; blank means none."""
    text = str(value).strip()
    if not text:
        return None
    try:
        return parse_price(text)
    except ValueError as exc:
        raise ToolError(f"price_per_unit: {exc}") from None


def supplier_link(value: str) -> str:
    """As the part form reads it: a bare "example.com/x" is an https address."""
    return forms.URLField(assume_scheme="https").to_python(value)


def check_attribute_text(category: Category, attributes: dict[str, Any]) -> None:
    """The part form's length cap on typed values; a choice is as long as defined."""
    choices = {
        d.key
        for d in category.attribute_definitions.all()
        if d.type == AttributeDefinition.Type.CHOICE
    }
    for key, value in attributes.items():
        if key in choices or not isinstance(value, str):
            continue
        if len(value.strip()) > _MAX_ATTRIBUTE_TEXT:
            raise ToolError(
                f"attribute {key}: at most {_MAX_ATTRIBUTE_TEXT} characters."
            )


class BomLine(BaseModel):
    """One bill-of-materials line: a part and how much the project needs."""

    model_config = ConfigDict(extra="forbid")

    part_id: Id
    quantity: Quantity


class Supply(BaseModel):
    """What a job uses of one part, in the part's unit or with its own ("6 in")."""

    model_config = ConfigDict(extra="forbid")

    part_id: Id
    quantity: Quantity


class KitLine(BaseModel):
    """One item of a tool kit."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=200)]
    quantity: Annotated[int, Field(strict=True, ge=1)] = 1
    missing: Annotated[int, Field(strict=True, ge=0)] = 0


def _amounts(supplies: list[Supply], *, taking: bool = False) -> list:
    """(part, base units) for each line; `taking` them from stock, "all of it" typed in
    another unit means exactly what is available."""
    parts = PartType.objects.in_bulk([s.part_id for s in supplies])
    out = []
    for supply in supplies:
        part = parts.get(supply.part_id)
        if part is None:
            raise ToolError(f"No part with id {supply.part_id}.")
        name = f"quantity of part {part.pk}"
        current = stock.available(part) if taking else None
        amount = parse_qty(supply.quantity, part.unit, name, current=current)
        out.append((part, amount))
    return out


def _tool_row(part_id: int | None, stock_item_id: int | None) -> StockItem:
    """The tool row a write works on: the one named, or the tool's only one in stock."""
    if stock_item_id is not None:
        item = get_row(StockItem, stock_item_id, "stock item")
        if part_id is not None and item.part_type_id != part_id:
            raise ToolError(f"Stock item {item.pk} does not belong to part {part_id}.")
        return item
    if part_id is None:
        raise ToolError("Give part_id or stock_item_id.")
    part = get_row(PartType, part_id, "part")
    rows = list(StockItem.objects.filter(part_type=part, quantity__gt=0)[:2])
    if len(rows) != 1:
        raise ToolError(
            f"{part.name} has {'no' if not rows else 'more than one'} unit in stock; "
            "give stock_item_id (see search_tools)."
        )
    return rows[0]


@tool(write=True)
def save_job(
    name: PartName,
    supplies: Annotated[list[Supply], Field(max_length=50)],
    job_id: Id | None = None,
    part_id: Id | None = None,
    stock_item_id: Id | None = None,
    every_days: Annotated[int, Field(strict=True, ge=1, le=36500)] | None = None,
    due_on: datetime.date | None = None,
    notes: Annotated[str, Field(max_length=2000)] = "",
) -> dict:
    """Add or change a maintenance job on an individually tracked tool. Writes data but
    changes no stock.

    Without `job_id` a job is added: name the tool with `part_id` (or `stock_item_id` when
    there are several units). With `job_id` the whole job is REPLACED and is no longer
    finished, so send every field (see list_jobs): an omitted `every_days`, `due_on` or
    `notes` is cleared, and `supplies` is the complete list of {part_id, quantity} used
    each time (may be empty). `every_days` repeats the job; `due_on` is the one date, or
    the next one. A tool cannot be a supply.
    """
    name = clean_name(name)
    job = item = None
    if job_id is not None:
        if part_id is not None or stock_item_id is not None:
            raise ToolError("A job stays on its tool; give only job_id to change it.")
        job = get_row(MaintenanceTask, job_id, "job")
    else:
        item = _tool_row(part_id, stock_item_id)
    job = tools.save_job(
        item,
        job=job,
        name=name,
        every_days=every_days,
        due_on=due_on,
        notes=notes,
        supplies=_amounts(supplies),
    )
    return job_dict(JOBS.get(pk=job.pk))


def _job_now(event: AuditEvent, arguments: dict) -> dict:
    log = event.changes.get(model="inventory.MaintenanceLog")
    return {
        "used": log.after["used"],
        "job": job_dict(JOBS.get(pk=arguments["job_id"])),
    }


@tool(write=True)
@once(_job_now)
def complete_job(
    job_id: Id,
    done_on: datetime.date | None = None,
    note: Reason = "",
    amounts: Annotated[list[Supply], Field(max_length=50)] | None = None,
    request_id: RequestId = None,
) -> dict:
    """Record that a maintenance job was done. Writes data and CHANGES STOCK.

    Takes each supply from stock, logs the run and sets the next due date (`done_on` plus
    `every_days`; a one-date job becomes finished). `done_on` defaults to today. `amounts`
    ([{part_id, quantity}]) replaces what a supply usually takes ("0" takes none). No more
    than is available is taken: `short` says what was cut and who holds the rest. One
    audit event, which a person can undo in the web audit log.
    """
    job = get_row(MaintenanceTask, job_id, "job")
    used = (
        None
        if amounts is None
        else {p.pk: q for p, q in _amounts(amounts, taking=True)}
    )
    log, short = tools.done(
        job, done_on or timezone.localdate(), note=note, amounts=used
    )
    return {"used": log.used, "short": short, "job": job_dict(JOBS.get(pk=job.pk))}


def _units(text: str | None, name: str = "quantity") -> int | None:
    return None if text is None else parse_qty(text, "count", name)


def _take_out_result(checkout: Checkout) -> dict:
    broken = checkout.stock_item.condition == StockItem.Condition.BROKEN
    return {
        "take_out": checkout_dict(checkout),
        "warning": "This tool is broken." if broken else None,
    }


def _taken_out(event: AuditEvent, arguments: dict) -> dict:
    change = event.changes.get(model="inventory.Checkout")
    return _take_out_result(CHECKOUTS.get(pk=change.object_id))


@tool(write=True)
@once(_taken_out)
def take_out(
    part_id: Id | None = None,
    stock_item_id: Id | None = None,
    quantity: Quantity = "1",
    project_id: Id | None = None,
    holder: Annotated[str, Field(max_length=200)] = "",
    request_id: RequestId = None,
) -> dict:
    """Record that a tool is taken out, for a project or with a person. Writes data;
    stock, location and availability are unchanged.

    Name the tool with `part_id`, or `stock_item_id` when it has several rows. Give
    exactly one of `project_id` (a planned or active project) and `holder` (a free-text
    name). `quantity` is how many of a counted tool. `warning` says if the tool is broken;
    it is still taken out.
    """
    item = _tool_row(part_id, stock_item_id)
    project = None if project_id is None else get_row(Project, project_id, "project")
    checkout = tools.take_out(item, _units(quantity), project=project, holder=holder)
    return _take_out_result(checkout)


def _returned(event: AuditEvent, arguments: dict) -> dict:
    checkout = CHECKOUTS.get(pk=arguments["checkout_id"])
    return {"take_out": checkout_dict(checkout)}


@tool(write=True)
@once(_returned)
def return_tool(
    checkout_id: Id, quantity: Quantity | None = None, request_id: RequestId = None
) -> dict:
    """Return a tool that was taken out. Writes data; stock is unchanged.

    `checkout_id` comes from search_tools or get_project. Without `quantity` everything
    still out on it is returned; with it only that many, and the rest stays out.
    """
    checkout = get_row(Checkout, checkout_id, "take-out")
    tools.return_tool(checkout, _units(quantity))
    return {"take_out": checkout_dict(CHECKOUTS.get(pk=checkout.pk))}


def _part_now(event: AuditEvent, arguments: dict) -> dict:
    return _part_result(int(event.changes.get(model="inventory.PartType").object_id))


@tool(write=True)
@once(_part_now)
def write_off(
    reason: Annotated[str, Field(min_length=1, max_length=200)],
    part_id: Id | None = None,
    stock_item_id: Id | None = None,
    quantity: Quantity = "1",
    checkout_id: Id | None = None,
    request_id: RequestId = None,
) -> dict:
    """Remove a lost or discarded tool from stock. Writes data and CHANGES STOCK.

    Name it with `part_id` (or `stock_item_id` when it has several rows). An individually
    tracked tool that is out has its take-out closed. For a counted tool `checkout_id`
    writes off units that are out on it; without it they come from those in place. One
    audit event, which a person can undo in the web audit log.
    """
    checkout = None
    if checkout_id is not None:
        checkout = get_row(Checkout, checkout_id, "take-out")
        if part_id is None and stock_item_id is None:
            stock_item_id = checkout.stock_item_id
    item = _tool_row(part_id, stock_item_id)
    tools.write_off(item, _units(quantity), reason, checkout=checkout)
    return _part_result(item.part_type_id)


@tool(write=True)
def set_kit(
    items: Annotated[list[KitLine], Field(max_length=200)],
    part_id: Id | None = None,
    stock_item_id: Id | None = None,
) -> dict:
    """Set the contents checklist of an individually tracked tool kit (a socket set, a
    bit box). Writes data; stock is unchanged.

    Name it with `part_id`, or `stock_item_id` when there are several units. `items` is
    the WHOLE list and replaces the old one (see search_tools), so send every item:
    {name, quantity, missing}, where `missing` is how many of `quantity` are not there.
    """
    item = _tool_row(part_id, stock_item_id)
    tools.set_kit(item, [(i.name, i.quantity, i.missing) for i in items])
    return _part_result(item.part_type_id)


@tool(write=True)
def set_condition(
    condition: Literal["ok", "needs_repair", "broken"],
    part_id: Id | None = None,
    stock_item_id: Id | None = None,
) -> dict:
    """Set the condition of an individually tracked tool. Writes data; stock is unchanged.

    Name it with `part_id`, or `stock_item_id` when there are several units.
    """
    item = _tool_row(part_id, stock_item_id)
    tools.set_condition(item, condition)
    return _part_result(item.part_type_id)


def _part_result(part_id: int, *, detail: bool = False) -> dict:
    part = PartType.objects.select_related("category").get(pk=part_id)
    items = StockItem.objects.filter(part_type=part).select_related(
        "location", "part_type"
    )
    return {
        **part_dict(part, detail=detail),
        "stock": [stock_item_dict(i) for i in items[:100]],
    }


@tool(write=True)
def add_part(
    category: Annotated[str, Field(min_length=1, max_length=100)],
    name: PartName,
    unit: Literal[tuple(UNITS)],
    attributes: dict[str, Any] | None = None,
    min_stock: Quantity | None = None,
    initial_quantity: Quantity | None = None,
    location_id: Id | None = None,
    is_tool: bool = False,
    tracked_individually: bool = False,
    container: Annotated[str, Field(max_length=50)] = "",
    container_size: Quantity | None = None,
    notes: Notes = "",
    supplier_url: SupplierUrl = "",
    price_per_unit: Quantity | None = None,
    mark: Mark = "",
) -> dict:
    """Create a new part type, optionally with its first stock. Writes data.

    Use only after search_parts shows the part does not exist yet. `category` is an
    existing category name (see list_categories, which also lists the attribute keys that
    `attributes` may use). `unit` is a count (count, pair, pack), length (mm, cm, m, in, ft,
    yd), weight (mg, g, kg, oz, lb) or US volume (ml, l, fl_oz, pt, qt, gal) and cannot be
    changed once stock exists.
    `min_stock` is the low-stock threshold in that unit (low when on hand
    minus reserved is below it). Giving `initial_quantity` AND
    `location_id` also receives that much stock into the location, which changes on-hand
    stock; both are given together or not at all. Quantities are decimal text such as
    "12.5", or carry another unit of the same kind ("6 in"), which is converted. One
    audit event covers the part and its stock.

    `is_tool` marks something kept, not used up (unit must be count). `tracked_individually`
    gives each physical item its own stock row (a tool row then holds 1).

    For bottles and the like, `container_size` is what a full one holds in `unit` and
    `container` its name ("bottle"); it needs `tracked_individually`, and each container
    is then one stock row. `initial_quantity` is then one container, at most
    `container_size`; receive several with adjust_stock's `containers`.


    `price_per_unit` is decimal text per one `unit`. `mark` is the icon shown while the
    part has no photo.
    """
    name = clean_name(name)
    cat = Category.objects.filter(name__iexact=category.strip()).first()
    if cat is None:
        raise ToolError(f"No category named {category!r}; call list_categories.")
    if (initial_quantity is None) != (location_id is None):
        raise ToolError("initial_quantity and location_id must be given together.")
    check_attribute_text(cat, attributes or {})
    price = None if price_per_unit is None else price_micros(price_per_unit)
    minimum = None if min_stock is None else parse_qty(min_stock, unit, "min_stock")
    size = None
    if container_size is not None:
        size = parse_qty(container_size, unit, "container_size")
        if size == 0:
            raise ToolError("container_size must be greater than zero.")
    location = amount = None
    if location_id is not None:
        location = get_row(Location, location_id, "location")
        amount = parse_qty(initial_quantity, unit, "initial_quantity")
        if amount == 0:
            raise ToolError("initial_quantity must be greater than zero.")
    summary = f"Added part {name}"
    with transaction.atomic(), audit_action("part.create", summary) as a:
        a.require_write()
        part = catalog.create_part_type(
            cat,
            name,
            unit,
            attributes or {},
            min_stock=minimum,
            is_tool=is_tool,
            tracked_individually=tracked_individually,
            container=container.strip(),
            container_size=size,
            notes=notes.strip(),
            supplier_url=supplier_link(supplier_url),
            price_micros=price,
            mark=mark,
        )
        if location is not None:
            stock.receive(part, location, amount)
            # The joined receive overwrote the summary; restore the whole story.
            a.summary = f"{summary} with {format_amount(amount, unit)}"
    return _part_result(part.pk, detail=True)


def _stock_target(
    part: PartType, location: Location | None, stock_item_id: int | None
) -> StockItem | None:
    """The existing row to change, or None when stock must be received into `location`."""
    if stock_item_id is not None:
        item = get_row(StockItem, stock_item_id, "stock item")
        if item.part_type_id != part.pk:
            raise ToolError(f"Stock item {item.pk} does not belong to part {part.pk}.")
        if location is not None and item.location_id != location.pk:
            raise ToolError(f"Stock item {item.pk} is not in location {location.pk}.")
        return item
    if location is not None:
        if part.tracked_individually:
            return None
        return StockItem.objects.filter(
            part_type=part, location=location, is_instance=False
        ).first()
    items = StockItem.objects.filter(part_type=part)
    # Emptied rows are not places: they only count when nothing else is left.
    rows = list(items.filter(quantity__gt=0)[:2]) or list(items[:2])
    if len(rows) > 1:
        raise ToolError(
            "This part has stock in several places; give location_id or "
            "stock_item_id (see get_part)."
        )
    return rows[0] if rows else None


def _adjusted(event: AuditEvent, arguments: dict) -> dict:
    return _part_result(arguments["part_id"])


@tool(write=True)
@once(_adjusted)
def adjust_stock(
    part_id: Id,
    delta: Quantity | None = None,
    set_to: Quantity | None = None,
    location_id: Id | None = None,
    stock_item_id: Id | None = None,
    reason: Reason = "",
    containers: Annotated[int, Field(strict=True, ge=1, le=stock.MAX_CONTAINERS)]
    | None = None,
    label: Annotated[str, Field(max_length=200)] = "",
    initial_quantity: Quantity | None = None,
    request_id: RequestId = None,
) -> dict:
    """Change on-hand stock of a part: receive, remove or recount. Writes data.

    Give exactly one of `delta` (signed amount: "5" receives, "-2" removes), `set_to`
    (recount the row to this total) or `containers` (receive that many full containers
    of a part with a container size into `location_id`). Quantities are decimal text in the part's unit, or
    with another unit of the same kind ("6 in"), which is converted.
    Say where with `location_id` (the lot there; created when receiving) or
    `stock_item_id` (one row, needed for tracked items such as spools); either may be
    omitted when the part has stock in only one place. Removal is refused when the row
    would go negative or when it would take stock that projects have reserved (the error
    names the holding projects). `reason` is recorded in the audit log. Use
    reserve_for_project instead to hold stock without changing on-hand.

    Only when receiving: `label` is a serial or note kept with the stock, and
    `initial_quantity` is the full amount of a new tracked item (a spool), not for tools.
    """
    part = get_row(PartType, part_id, "part")
    if sum(v is not None for v in (delta, set_to, containers)) != 1:
        raise ToolError("Give exactly one of delta, set_to or containers.")
    label = label.strip()
    location = (
        None if location_id is None else get_row(Location, location_id, "location")
    )
    if containers is not None:
        if location is None or stock_item_id is not None:
            raise ToolError("containers needs location_id and no stock_item_id.")
        if initial_quantity is not None:
            raise ToolError("initial_quantity does not apply to containers.")
        with transaction.atomic(), audit_action("stock.receive") as a:
            a.require_write()
            stock.receive_containers(part, location, containers, label=label)
            if reason:
                a.summary = f"{a.summary}: {reason}"
        return _part_result(part.pk)
    full = None
    if initial_quantity is not None:
        if part.is_tool:
            raise ToolError("A tool has no full amount; omit initial_quantity.")
        full = parse_qty(initial_quantity, part.unit, "initial_quantity")
    item = _stock_target(part, location, stock_item_id)
    current = None if item is None else item.quantity
    amount = (
        parse_qty(delta, part.unit, "delta", allow_negative=True, current=current)
        if set_to is None
        else parse_qty(set_to, part.unit, "set_to", current=current)
    )
    if label or full is not None:
        if amount <= 0 or (set_to is not None and item is not None):
            raise ToolError("label and initial_quantity apply only when receiving.")
        if item is not None:
            if item.is_instance:
                raise ToolError(
                    "label and initial_quantity describe a new item; give location_id "
                    "without stock_item_id."
                )
            location, item = item.location, None
    if item is not None:
        if set_to is None:
            stock.adjust(item, amount, reason=reason)
        else:
            stock.set_quantity(item, amount, reason=reason)
        return _part_result(part.pk)
    # No row yet: only receiving creates one.
    if location is None:
        raise ToolError("This part has no stock yet; give location_id to receive it.")
    if part.tracked_individually and (set_to is not None or amount <= 0):
        raise ToolError("Give stock_item_id to remove from or recount a tracked item.")
    if amount <= 0:
        raise ToolError(
            "There is no matching stock row to remove from or recount; "
            "use a positive amount to receive."
        )
    summary = f"Received {format_amount(amount, part.unit)} of {part.name}"
    with transaction.atomic(), audit_action("stock.receive") as a:
        a.require_write()
        stock.receive(part, location, amount, label=label, initial_quantity=full)
        # The joined receive set the summary; add the caller's reason to it.
        a.summary = f"{summary}: {reason}" if reason else summary
    return _part_result(part.pk)


@tool(write=True)
def create_project(
    name: PartName,
    lines: Annotated[list[BomLine], Field(max_length=200)],
    status: Literal["planned", "active"] = "planned",
    description: str = "",
) -> dict:
    """Create a project with its bill of materials. Writes data but changes no stock.

    `lines` is a list of {part_id, quantity}: one line per part, quantity in the part's
    unit as decimal text (or with another unit of the same kind, such as "6 in"). Nothing is reserved; call reserve_for_project afterwards to hold
    stock. `status` is planned (default) or active. `description` is free text.
    """
    name = clean_name(name)
    parts = PartType.objects.in_bulk([line.part_id for line in lines])
    bom = []
    for line in lines:
        part = parts.get(line.part_id)
        if part is None:
            raise ToolError(f"No part with id {line.part_id}.")
        bom.append(
            (part, parse_qty(line.quantity, part.unit, f"quantity of part {part.pk}"))
        )
    project = project_service.create_project(
        name, bom, description=description.strip(), status=status
    )
    return project_detail(project)


def _bom_parts(project: Project, part_ids: list[int] | None) -> list[PartType] | None:
    """The BOM parts to act on, in the order given; None means every line."""
    if part_ids is None:
        return None
    wanted = list(dict.fromkeys(part_ids))
    on_bom = {
        line.part_type_id: line.part_type
        for line in ProjectLine.objects.filter(
            project=project, part_type_id__in=wanted
        ).select_related("part_type")
    }
    missing = [pid for pid in wanted if pid not in on_bom]
    if missing:
        raise ToolError(f"The project has no line for part id {missing[0]}.")
    return [on_bom[pid] for pid in wanted]


def _hold_change(
    action: str,
    verb: str,
    service,
    project_id: int,
    part_ids: list[int] | None,
) -> dict:
    project = get_row(Project, project_id, "project")
    parts = _bom_parts(project, part_ids)
    moved: dict[int, int] = {}
    with transaction.atomic(), audit_action(action) as a:
        a.require_write()
        if parts is None:
            moved = service(project)
        else:
            for part in parts:
                moved.update(service(project, part))
        # Each joined call summarised only itself; say what the whole action moved.
        a.summary = reservations.summarise(verb, project, moved)
    names = PartType.objects.in_bulk(moved)
    return {
        "changed": [
            {
                "part_id": pid,
                "part": names[pid].name,
                "amount": qty(amount, names[pid].unit),
            }
            for pid, amount in moved.items()
        ],
        **project_detail(project),
    }


PartIds = Annotated[list[Id], Field(max_length=200)] | None


@tool(write=True)
def reserve_for_project(project_id: Id, part_ids: PartIds = None) -> dict:
    """Hold (reserve) stock for a planned or active project. Writes data; on-hand stock
    is unchanged but the held amount is no longer available to other projects or removals.

    Holds as much as is available, up to what each line still needs, for the given
    `part_ids` (must be on the project's BOM) or for every line when omitted; a short
    project simply holds less. Returns what was newly held and the updated project.
    """
    return _hold_change(
        "project.reserve",
        "Reserved",
        reservations.reserve,
        project_id,
        part_ids,
    )


@tool(write=True)
def release_reservations(project_id: Id, part_ids: PartIds = None) -> dict:
    """Release (un-reserve) a project's held stock so others can use it. Writes data;
    on-hand stock is unchanged.

    Releases the whole hold for the given `part_ids` or for every line when omitted.
    Returns what was released and the updated project.
    """
    return _hold_change(
        "project.release",
        "Released stock for",
        reservations.release,
        project_id,
        part_ids,
    )


@tool(write=True)
def set_project_status(
    project_id: Id,
    status: Literal["planned", "active", "done", "cancelled"],
    allow_partial: bool = False,
) -> dict:
    """Move a project to a new status. Writes data and CAN CHANGE STOCK.

    "done" consumes the BOM from stock (on-hand drops) and cannot be reopened; it is
    refused, with the list of short parts and nothing changed, when stock is
    insufficient (run check_project_availability first). With `allow_partial` true it
    consumes what is available instead. "cancelled" releases all holds and is final.
    planned and active only toggle between each other.
    """
    project = get_row(Project, project_id, "project")
    project = project_service.set_status(project, status, allow_partial=allow_partial)
    return project_detail(project)
