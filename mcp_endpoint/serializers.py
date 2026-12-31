"""Plain-dict views of model rows for MCP tool output.

Quantities are `{"amount": "12.5", "unit": "g"}` (exact decimal text from
`inventory.units`, never floats). Ids are always included. Nothing here exposes file
bytes or storage names: photos carry metadata and the web path `/photos/<id>/` only.
"""

from decimal import Decimal

from audit.models import AuditChange, AuditEvent
from inventory.models import (
    Checkout,
    MaintenanceTask,
    PartPhoto,
    PartType,
    StockItem,
)
from inventory.units import format_quantity
from projects.models import Project, ProjectLine
from projects.services.availability import LineStatus

# Fields of a photo snapshot that hold storage names or content hashes.
_PHOTO_PRIVATE_FIELDS = {"file", "thumb", "sha256"}


def qty(base: int, unit: str) -> dict:
    return {"amount": format_quantity(base, unit), "unit": unit}


def opt_qty(base: int | None, unit: str) -> dict | None:
    return None if base is None else qty(base, unit)


def is_low(part: PartType) -> bool:
    """Low stock is `on_hand - reserved < min_stock`; no minimum, never flagged.

    The same rule is written in core/views.py, inventory/filters.py and
    mcp_endpoint/tools/read.py (as queries) and inventory/views_catalog.py; keep them in step.
    """
    return part.min_stock is not None and part.on_hand - part.reserved < part.min_stock


def price_text(micros: int | None) -> str | None:
    """Price per display unit as exact decimal text (at least two places)."""
    if micros is None:
        return None
    text = f"{Decimal(micros) / 1_000_000:f}"
    whole, _, fraction = text.partition(".")
    return f"{whole}.{fraction.rstrip('0').ljust(2, '0')}"


def photo_dict(photo: PartPhoto) -> dict:
    return {
        "id": photo.pk,
        "caption": photo.caption,
        "is_primary": photo.is_primary,
        "width": photo.width,
        "height": photo.height,
        "path": f"/photos/{photo.pk}/",
    }


def part_dict(part: PartType, *, detail: bool = False) -> dict:
    """A part type with its counters. `detail` adds visible attributes, notes and the live
    photos' metadata (ordered by `position`)."""
    unit = part.unit
    data = {
        "id": part.pk,
        "code": part.code,
        "name": part.name,
        "category": {"id": part.category_id, "name": part.category.name},
        "unit": unit,
        "mark": part.mark,
        "tracked_individually": part.tracked_individually,
        "is_tool": part.is_tool,
        "container": part.container,
        "container_size": opt_qty(part.container_size, unit),
        "on_hand": qty(part.on_hand, unit),
        "reserved": qty(part.reserved, unit),
        "available": qty(part.on_hand - part.reserved, unit),
        "min_stock": opt_qty(part.min_stock, unit),
        "low_stock": is_low(part),
    }
    if detail:
        visible = {d.key for d in part.category.attribute_definitions.all()}
        data["attributes"] = {k: v for k, v in part.attributes.items() if k in visible}
        data["notes"] = part.notes
        data["supplier_url"] = part.supplier_url
        data["price_per_unit"] = price_text(part.price_micros)
        data["photos"] = [
            photo_dict(p)
            for p in part.photos.filter(removed_at__isnull=True).order_by(
                "position", "id"
            )
        ]
    return data


def stock_item_dict(item: StockItem) -> dict:
    unit = item.part_type.unit
    return {
        "id": item.pk,
        "code": item.code,
        "location": {
            "id": item.location_id,
            "name": item.location.name,
            "code": item.location.code,
        },
        "quantity": qty(item.quantity, unit),
        "is_instance": item.is_instance,
        "initial_quantity": opt_qty(item.initial_quantity, unit),
        "label": item.label,
    }


def checkout_dict(checkout: Checkout) -> dict:
    """A take-out. `select_related("stock_item__part_type", "project")` for many."""
    tool = checkout.stock_item.part_type
    returned = checkout.returned_at
    return {
        "checkout_id": checkout.pk,
        "part_id": tool.pk,
        "tool": tool.name,
        "stock_item_id": checkout.stock_item_id,
        "quantity": qty(checkout.quantity, tool.unit),
        "project_id": checkout.project_id,
        "project": checkout.project.name if checkout.project else None,
        "holder": checkout.holder or None,
        "taken_at": checkout.taken_at.isoformat(),
        "returned_at": returned.isoformat() if returned else None,
    }


def job_dict(job: MaintenanceTask) -> dict:
    """A maintenance job with its tool and supplies. Prefetch "supplies__part" and "logs"
    when asking for many."""
    tool = job.stock_item.part_type
    last = max((log.done_on for log in job.logs.all()), default=None)
    return {
        "id": job.pk,
        "name": job.name,
        "part_id": tool.pk,
        "tool": tool.name,
        "stock_item_id": job.stock_item_id,
        "every_days": job.every_days,
        "due_on": job.due_on.isoformat() if job.due_on else None,
        "due": job.is_due,
        "finished": job.finished,
        "last_done": last.isoformat() if last else None,
        "notes": job.notes,
        "supplies": [
            {
                "part_id": s.part_id,
                "part": s.part.name,
                "quantity": qty(s.quantity, s.part.unit),
                "available": qty(s.part.on_hand - s.part.reserved, s.part.unit),
            }
            for s in job.supplies.all()
        ],
    }


def project_dict(project: Project, shortfall_lines: int | None = None) -> dict:
    return {
        "id": project.pk,
        "name": project.name,
        "description": project.description,
        "status": project.status,
        "created_at": project.created_at.isoformat(),
        "completed_at": project.completed_at.isoformat()
        if project.completed_at
        else None,
        "short_lines": shortfall_lines,
    }


def line_dict(status: LineStatus, line: ProjectLine | None = None) -> dict:
    """One BOM line. `status` is the computed availability; `line` (when found) adds the
    stored quantity and consumed amount."""
    unit = status.part.unit
    data = {
        "part_id": status.part.pk,
        "part": status.part.name,
        "needed": qty(status.needed, unit),
        "held": qty(status.held, unit),
        "available": qty(status.available, unit),
        "shortfall": qty(status.shortfall, unit),
    }
    if line is not None:
        data["line_id"] = line.pk
        data["quantity"] = qty(line.quantity, unit)
        data["consumed"] = qty(line.consumed, unit)
    return data


def event_dict(event: AuditEvent, changes: list[AuditChange], total: int) -> dict:
    """An audit event with before/after per changed row. `changes` is the capped slice of
    its `total` changes."""
    return {
        "id": event.pk,
        "at": event.at.isoformat(),
        "source": event.source,
        "action": event.action,
        "summary": event.summary,
        "user": event.username,
        "token": event.token_name or None,
        "undone": event.undone_at is not None,
        "change_count": total,
        "changes_truncated": total > len(changes),
        "changes": [
            {
                "model": c.model,
                "object_id": c.object_id,
                "op": c.op,
                "before": _scrub(c.model, c.before),
                "after": _scrub(c.model, c.after),
            }
            for c in changes
        ],
    }


def _scrub(model: str, snapshot: dict | None) -> dict | None:
    if snapshot is not None and model == PartPhoto._meta.label:
        return {k: v for k, v in snapshot.items() if k not in _PHOTO_PRIVATE_FIELDS}
    return snapshot
