from django.db.models import F
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from audit.models import AuditEvent
from inventory.models import Location, PartType
from inventory.units import format_quantity
from projects.models import Project, ProjectLine

LOW_STOCK_LIMIT = 20
ATTENTION_LIMIT = 10
RECENT_EVENTS = 10


def low_stock_parts() -> list[dict]:
    """Parts whose free stock (on_hand - reserved) is under their minimum; no minimum, never flagged."""
    parts = (
        PartType.objects.filter(min_stock__isnull=False)
        .annotate(free=F("on_hand") - F("reserved"))
        .filter(free__lt=F("min_stock"))
        .order_by(F("free") - F("min_stock"), "name", "id")[:LOW_STOCK_LIMIT]
    )
    return [
        {
            "part": p,
            "available": format_quantity(p.free, p.unit),
            "min_stock": format_quantity(p.min_stock, p.unit),
        }
        for p in parts
    ]


def projects_needing_attention() -> list[dict]:
    """Planned/active projects with lines still short, in one query.

    Same shortfall rule as projects.services.availability.check, evaluated for every
    project at once instead of one query per project.
    """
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
    return list(short.values())[:ATTENTION_LIMIT]


def home(request: HttpRequest) -> HttpResponse:
    part_count = PartType.objects.count()
    location_count = Location.objects.count()
    project_count = Project.objects.count()
    return render(
        request,
        "core/home.html",
        {
            "low_stock": low_stock_parts(),
            "attention": projects_needing_attention(),
            "events": list(AuditEvent.objects.order_by("-at", "-id")[:RECENT_EVENTS]),
            "part_count": part_count,
            "location_count": location_count,
            "project_count": project_count,
            "workshop_empty": not (part_count or project_count),
        },
    )
