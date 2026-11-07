"""Read-only availability check for a project's bill of materials (PLAN 2.5)."""

from dataclasses import dataclass

from inventory.models import PartType
from projects.models import Project, ProjectLine


@dataclass(frozen=True)
class LineStatus:
    part: PartType
    needed: int  # still to consume: quantity - consumed
    held: int  # this line's own hold
    available: int  # on_hand - reserved: free stock after every project's holds
    shortfall: int  # what would still be missing: max(0, needed - (held + available))


def check(project: Project) -> list[LineStatus]:
    """One status per line. A single query, so the counters are read as one snapshot."""
    lines = ProjectLine.objects.filter(project=project).select_related("part_type")
    statuses = []
    for line in lines.order_by("id"):
        part = line.part_type
        needed = line.quantity - line.consumed
        available = part.on_hand - part.reserved
        statuses.append(
            LineStatus(
                part=part,
                needed=needed,
                held=line.reserved,
                available=available,
                shortfall=max(0, needed - (line.reserved + available)),
            )
        )
    return statuses
