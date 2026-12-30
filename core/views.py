from django.db.models import F, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from audit.models import AuditEvent
from inventory.models import PartType
from inventory.units import format_quantity
from projects.models import Project, ProjectLine

LOW_STOCK_LIMIT = 20
ATTENTION_LIMIT = 10
RECENT_EVENTS = 10


def _low_parts() -> QuerySet[PartType]:
    """Parts with on_hand - reserved < min_stock; no minimum, never flagged. Tools are
    not listed here."""
    return PartType.objects.filter(
        min_stock__gt=F("on_hand") - F("reserved"), is_tool=False
    )


def low_stock_parts() -> list[dict]:
    """The low parts for the dashboard table, largest gap first."""
    parts = _low_parts().order_by(
        F("on_hand") - F("reserved") - F("min_stock"), "name", "id"
    )[:LOW_STOCK_LIMIT]
    return [
        {
            "part": p,
            "available": format_quantity(p.on_hand - p.reserved, p.unit),
            "min_stock": format_quantity(p.min_stock, p.unit),
        }
        for p in parts
    ]


def projects_needing_attention() -> list[dict]:
    """Planned/active projects with lines still short, in one query.

    Source of truth: projects.services.availability.check. This repeats its shortfall
    rule for every project at once instead of one query per project; a randomized test
    in core/tests compares the two so they cannot drift.
    """
    # Planned projects are included on purpose: they hold stock and can be short.
    lines = ProjectLine.objects.filter(
        project__status__in=[Project.Status.ACTIVE, Project.Status.PLANNED]
    ).select_related("project", "part_type")
    short: dict[int, dict] = {}
    for line in lines.order_by("project__name", "project_id", "id"):
        part = line.part_type
        needed = line.quantity - line.consumed
        free = part.on_hand - part.reserved
        if needed - (line.reserved + free) > 0:
            entry = short.setdefault(
                line.project_id, {"project": line.project, "short_lines": 0}
            )
            entry["short_lines"] += 1
    return sorted(
        short.values(), key=lambda r: (-r["short_lines"], r["project"].name.lower())
    )


def home(request: HttpRequest) -> HttpResponse:
    attention = projects_needing_attention()
    part_count = PartType.objects.filter(is_tool=False).count()
    return render(
        request,
        "core/home.html",
        {
            "low_stock": low_stock_parts(),
            "low_count": _low_parts().count(),
            "attention": attention[:ATTENTION_LIMIT],
            "attention_total": len(attention),
            "open_project_count": Project.objects.filter(
                status__in=[Project.Status.ACTIVE, Project.Status.PLANNED]
            ).count(),
            "events": list(AuditEvent.objects.order_by("-at", "-id")[:RECENT_EVENTS]),
            "part_count": part_count,
            "workshop_empty": not (
                PartType.objects.exists() or Project.objects.exists()
            ),
        },
    )
