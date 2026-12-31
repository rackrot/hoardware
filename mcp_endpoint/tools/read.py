"""Read tools: they never change data. Each is a thin query over models and services."""

from typing import Literal

from django.db.models import F, Q, QuerySet
from django.db.models.functions import Lower
from django.utils import timezone

from audit.models import AuditChange, AuditEvent
from inventory.labels import location_paths
from inventory.models import (
    Category,
    Checkout,
    KitItem,
    Location,
    MaintenanceTask,
    PartType,
    StockItem,
)
from mcp_endpoint.serializers import (
    checkout_dict,
    event_dict,
    job_dict,
    line_dict,
    part_dict,
    project_dict,
    qty,
    stock_item_dict,
)
from mcp_endpoint.tools.common import (
    DEFAULT_LIMIT,
    Id,
    Limit,
    Offset,
    get_row,
    page,
    tool,
)
from projects.models import Project, ProjectLine
from projects.services import availability
from projects.services.projects import HOLDING_STATUSES
from shopping import services as shopping

MAX_CHANGES_PER_EVENT = 50
_PART_LIST = PartType.objects.select_related("category")

CHECKOUTS = Checkout.objects.select_related("stock_item__part_type", "project")


def _matching(
    query: str | None, category: str | None, location_id: int | None
) -> QuerySet[PartType]:
    """The text, category and location filters of the part and tool searches."""
    parts = _PART_LIST.all()
    for word in (query or "").split():
        parts = parts.filter(
            Q(name__icontains=word)
            | Q(notes__icontains=word)
            | Q(code__iexact=word)
            | Q(category__name__icontains=word)
        )
    if category:
        parts = parts.filter(category__name__iexact=category.strip())
    if location_id is not None:
        location = get_row(Location, location_id, "location")
        parts = parts.filter(
            stock_items__location__path__startswith=location.path,
            stock_items__quantity__gt=0,
        ).distinct()
    return parts


@tool(write=False)
def search_parts(
    query: str | None = None,
    category: str | None = None,
    location_id: Id | None = None,
    low_stock_only: bool = False,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> dict:
    """Find part types and see how much is on hand, reserved and available.

    Use this first to turn a name or description ("100k resistor", "M3 screws") into a
    part_id before any other tool. `query` is split into words; every word must appear in
    the part's name, notes, code or category name (case-insensitive). `category` is an
    exact category name. `location_id` limits to parts with stock in that location or any
    location under it. `low_stock_only` keeps parts whose available quantity (on hand minus
    reserved) is below their minimum. Results are sorted by name; `truncated` is true when
    more matched beyond this page; `offset` skips that many results to read the next one. `limit`
    (default 25, max 100). Tools are not included (see search_tools). Read only:
    changes nothing.
    """
    parts = _matching(query, category, location_id).filter(is_tool=False)
    if low_stock_only:
        parts = parts.filter(min_stock__gt=F("on_hand") - F("reserved"))
    found, truncated = page(parts, limit, offset)
    return {"parts": [part_dict(p) for p in found], "truncated": truncated}


@tool(write=False)
def search_tools(
    query: str | None = None,
    category: str | None = None,
    location_id: Id | None = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> dict:
    """Find tools (things kept, not used up: hand and power tools, instruments, machines)
    with their stock rows; each row's location is where the tool lives, its `condition`
    (individually tracked tools only) whether it is usable, `take_outs` who has units
    of it now, and `contents` a kit's checklist with how many of each are missing.

    The filters work as in search_parts, which does not list tools. A tool's part_id
    works with get_part and adjust_stock. Read only.
    """
    tools = _matching(query, category, location_id).filter(is_tool=True)
    found, truncated = page(tools, limit, offset)
    rows: dict[int, list[StockItem]] = {}
    for item in (
        StockItem.objects.filter(part_type__in=found)
        .exclude(quantity=0, is_instance=False)
        .select_related("location", "part_type")
    ):
        rows.setdefault(item.part_type_id, []).append(item)
    paths = location_paths([i.location for items in rows.values() for i in items])
    contents: dict[int, list[dict]] = {}
    for line in KitItem.objects.filter(stock_item__part_type__in=found):
        contents.setdefault(line.stock_item_id, []).append(
            {"name": line.name, "quantity": line.quantity, "missing": line.missing}
        )
    taken: dict[int, list[dict]] = {}
    for checkout in CHECKOUTS.filter(stock_item__part_type__in=found, returned_at=None):
        taken.setdefault(checkout.stock_item_id, []).append(checkout_dict(checkout))
    out = []
    for part in found:
        stock = []
        for item in rows.get(part.pk, []):
            row = stock_item_dict(item)
            row["location"]["full_name"] = paths[item.location_id]
            row["condition"] = item.condition if part.tracked_individually else None
            row["take_outs"] = taken.get(item.pk, [])
            row["contents"] = contents.get(item.pk, [])
            stock.append(row)
        out.append({**part_dict(part), "stock": stock})
    return {"tools": out, "truncated": truncated}


JOBS = MaintenanceTask.objects.select_related("stock_item__part_type").prefetch_related(
    "supplies__part", "logs"
)


@tool(write=False)
def list_jobs(
    part_id: Id | None = None,
    due_only: bool = False,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> dict:
    """List maintenance jobs on tools, earliest due date first (jobs with no date last),
    with each job's supplies and what is available of them.

    `part_id` limits to one tool. `due_only` keeps jobs due today or earlier on a tool
    that is still there. A `finished` job is a one-date job already done. Read only.
    """
    jobs = JOBS.order_by(F("due_on").asc(nulls_last=True), Lower("name"), "id")
    if part_id is not None:
        jobs = jobs.filter(stock_item__part_type=get_row(PartType, part_id, "part"))
    if due_only:
        jobs = jobs.filter(
            finished=False,
            due_on__lte=timezone.localdate(),
            stock_item__quantity__gt=0,
        )
    found, truncated = page(jobs, limit, offset)
    return {"jobs": [job_dict(j) for j in found], "truncated": truncated}


@tool(write=False)
def get_part(part_id: Id) -> dict:
    """Full detail for one part type: attributes, notes, supplier, stock per location (and
    per tracked instance such as a spool), the projects holding some of it, and photo
    metadata (id, caption, size and a web path; see get_photo for the image).

    Use after search_parts when you need where the stock is or who has reserved it, for
    example to pick a location_id or stock_item_id for adjust_stock. Read only.
    """
    part = get_row(PartType, part_id, "part")
    items, items_truncated = page(
        StockItem.objects.filter(part_type=part)
        .select_related("location", "part_type")
        .order_by("location__path", "id"),
        100,
    )
    holds, holds_truncated = page(
        ProjectLine.objects.filter(
            part_type=part, reserved__gt=0, project__status__in=HOLDING_STATUSES
        )
        .select_related("project")
        .order_by("project__name", "id"),
        100,
    )
    return {
        **part_dict(part, detail=True),
        "stock": [stock_item_dict(i) for i in items],
        "stock_truncated": items_truncated,
        "held_by": [
            {
                "project_id": line.project_id,
                "project": line.project.name,
                "status": line.project.status,
                "reserved": qty(line.reserved, part.unit),
            }
            for line in holds
        ],
        "held_by_truncated": holds_truncated,
    }


@tool(write=False)
def list_categories(limit: Limit = DEFAULT_LIMIT, offset: Offset = 0) -> dict:
    """List part categories with their attribute schemas (id, key, label, type, choices,
    required).

    Call this before add_part: add_part needs an existing category name and an
    `attributes` object whose keys come from that category's schema. Read only.
    """
    categories, truncated = page(
        Category.objects.prefetch_related("attribute_definitions"), limit, offset
    )
    return {
        "categories": [
            {
                "id": c.pk,
                "name": c.name,
                "description": c.description,
                "attributes": [
                    {
                        "id": d.pk,
                        "key": d.key,
                        "label": d.label,
                        "type": d.type,
                        "choices": d.choices,
                        "required": d.required,
                    }
                    for d in c.attribute_definitions.all()
                ],
            }
            for c in categories
        ],
        "truncated": truncated,
    }


@tool(write=False)
def list_locations(
    parent_id: Id | None = None, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0
) -> dict:
    """List storage locations (shelves, bins, drawers) with their ids and full names.

    Use to find a location_id for add_part or adjust_stock. Without `parent_id` every
    location is listed (parents before children); with it, only that location's
    descendants. Read only.
    """
    locations = Location.objects.all()
    if parent_id is not None:
        parent = get_row(Location, parent_id, "location")
        locations = locations.filter(path__startswith=parent.path).exclude(pk=parent.pk)
    found, truncated = page(locations, limit, offset)
    return {"locations": location_dicts(found), "truncated": truncated}


def location_dicts(locations: list[Location]) -> list[dict]:
    names = {
        pk: (name, parent)
        for pk, name, parent in Location.objects.values_list("id", "name", "parent_id")
    }

    def full_name(pk: int) -> str:
        parts = []
        while pk is not None:
            name, pk = names[pk]
            parts.append(name)
        return " / ".join(reversed(parts))

    return [
        {
            "id": loc.pk,
            "name": loc.name,
            "full_name": full_name(loc.pk),
            "code": loc.code,
            "parent_id": loc.parent_id,
        }
        for loc in locations
    ]


@tool(write=False)
def low_stock(limit: Limit = DEFAULT_LIMIT, offset: Offset = 0) -> dict:
    """List parts whose available quantity (on hand minus reserved) is below their minimum
    stock, largest gap first.

    Use to answer "what is running low?". A part with no minimum is never listed, nor is
    a tool. `gap` is how much more available stock is needed to reach the minimum. Read
    only.
    """
    parts, truncated = page(
        _PART_LIST.filter(
            min_stock__gt=F("on_hand") - F("reserved"), is_tool=False
        ).order_by(F("on_hand") - F("reserved") - F("min_stock"), Lower("name"), "id"),
        limit,
        offset,
    )
    return {
        "parts": [
            {**part_dict(p), "gap": qty(p.min_stock - p.on_hand + p.reserved, p.unit)}
            for p in parts
        ],
        "truncated": truncated,
    }


def _short_lines(project: Project) -> int | None:
    """Lines that cannot be covered; only meaningful while the project is open."""
    if project.status not in HOLDING_STATUSES:
        return None
    return sum(1 for s in availability.check(project) if s.shortfall)


@tool(write=False)
def list_projects(
    status: Literal["planned", "active", "done", "cancelled"] | None = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> dict:
    """List projects, newest first, with how many bill-of-materials lines are short.

    Use to find a project_id or see which open projects are blocked by missing parts.
    `short_lines` counts lines that stock cannot cover (null for done or cancelled
    projects). Optionally filter by `status`. Read only.
    """
    projects = Project.objects.all()
    if status:
        projects = projects.filter(status=status)
    found, truncated = page(projects, limit, offset)
    return {
        "projects": [project_dict(p, _short_lines(p)) for p in found],
        "truncated": truncated,
    }


def project_lines(project: Project) -> list[dict]:
    lines = {
        line.part_type_id: line for line in ProjectLine.objects.filter(project=project)
    }
    return [
        line_dict(status, lines.get(status.part.pk))
        for status in availability.check(project)
    ]


def project_detail(project: Project) -> dict:
    return {
        **project_dict(project, _short_lines(project)),
        "lines": project_lines(project),
        "tools_out": [
            checkout_dict(c)
            for c in CHECKOUTS.filter(project=project, returned_at=None)
        ],
    }


@tool(write=False)
def get_project(project_id: Id) -> dict:
    """One project with its bill of materials: per line the quantity needed, the amount
    held (reserved) for it, the amount consumed, what is available, and the shortfall.
    `tools_out` lists the tools still out for it.

    Use before reserve_for_project, release_reservations or set_project_status to see what
    would happen. Read only.
    """
    return project_detail(get_row(Project, project_id, "project"))


def _to_buy(row: shopping.ShoppingRow) -> dict:
    unit = row.part.unit
    return {
        "part_id": row.part.pk,
        "part": row.part.name,
        "to_buy": qty(row.to_buy, unit),
        "containers": row.containers,  # whole ones to buy; None if not sold that way
        "in_stock": qty(row.in_stock, unit),
        "available": qty(row.available, unit),
        "supplier_url": row.supplier_url,
        "estimated_cost": row.estimated_cost_display,
        "reasons": [_reason(r, unit) for r in row.reasons],
    }


def _reason(reason: shopping.Reason, unit: str) -> dict:
    project, job = reason.project, reason.job
    why = "project need" if project else "maintenance job" if job else "minimum stock"
    data = {
        "project_id": project.pk if project else None,
        "project": project.name if project else None,
        "why": why,
        "amount": qty(reason.amount, unit),
    }
    if job:
        data["job_id"] = job.pk
        data["job"] = job.name
        data["tool_part_id"] = job.stock_item.part_type_id
    return data


@tool(write=False)
def check_project_availability(project_id: Id) -> dict:
    """Can this project be completed with current stock, and what must be bought if not?

    Returns the per-line shortfall (same data as get_project) and a `to_buy` list with
    quantities, supplier links and estimated costs. `can_complete` is true when no line is
    short. Use before set_project_status(done). Read only: reserves nothing.
    """
    project = get_row(Project, project_id, "project")
    lines = project_lines(project)
    rows = shopping.build(project)
    return {
        "project": project_dict(project, _short_lines(project)),
        "can_complete": not any(s.shortfall for s in availability.check(project)),
        "lines": lines,
        "to_buy": [_to_buy(r) for r in rows],
        "estimated_cost": shopping.format_micros(shopping.total_cost_micros(rows)),
    }


@tool(write=False)
def shopping_list(limit: Limit = DEFAULT_LIMIT, offset: Offset = 0) -> dict:
    """The computed shopping list: parts to buy to cover open projects' unheld needs plus
    each part's minimum stock, and to have enough for the largest maintenance job that
    uses the part, with supplier URL and estimated cost. For a part bought in containers
    (bottles, say), `containers` is how many to buy and the cost is for that many.
    `ticked` marks a line someone already got (see set_shopping_tick).

    Nothing is stored; it reflects current stock and projects. `estimated_cost` totals the
    whole list, not just the `limit` rows returned. Read only.
    """
    rows = shopping.build()
    found, truncated = page(rows, limit, offset)
    return {
        "items": [{**_to_buy(r), "ticked": r.ticked} for r in found],
        "truncated": truncated,
        "estimated_cost": shopping.format_micros(shopping.total_cost_micros(rows)),
    }


@tool(write=False)
def recent_changes(
    limit: Limit = DEFAULT_LIMIT,
    source: Literal["web", "mcp", "import", "system"] | None = None,
    offset: Offset = 0,
) -> dict:
    """Recent audit-log events, newest first, each with the before and after values of the
    rows it changed (at most 50 changes per event).

    Use to see who changed what and when, for example to confirm a write took effect or
    review the AI client's own edits (source "mcp"). Undo is not available here: it is a
    human action in the web audit log. Read only.
    """
    events = AuditEvent.objects.all()
    if source:
        events = events.filter(source=source)
    found, truncated = page(events, limit, offset)
    out = []
    for event in found:
        changes = AuditChange.objects.filter(event=event)
        out.append(
            event_dict(event, list(changes[:MAX_CHANGES_PER_EVENT]), changes.count())
        )
    return {"events": out, "truncated": truncated}
