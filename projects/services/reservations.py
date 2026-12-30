"""Reserve and release stock for a project (PLAN 2.4, S7).

A hold is an amount against the part-type total, never a specific lot. Both functions work
only on planned or active projects, run in one transaction and move `ProjectLine.reserved`
and `PartType.reserved` together through the guarded updates in `projects.py`.
"""

from django.db import transaction

from audit.recorder import AuditAction, audit_action
from inventory.models import PartType
from inventory.units import format_amount
from projects.models import Project, ProjectLine
from projects.services.projects import (
    ProjectError,
    check_quantity,
    hold,
    open_project,
    release_hold,
)


def _target_lines(
    a: AuditAction,
    project: Project,
    part: PartType | None,
    quantity: int | None,
) -> list[ProjectLine]:
    """The freshly read, tracked lines an action applies to."""
    if part is None and quantity is not None:
        raise ProjectError("a quantity needs a part")
    if quantity is not None:
        check_quantity(quantity)
    lines = ProjectLine.objects.filter(project=project).select_related("part_type")
    lines = lines.order_by("id")
    if part is not None:
        lines = lines.filter(part_type_id=part.pk)
    found = list(lines)
    if part is not None and not found:
        raise ProjectError("the project has no line for that part")
    for line in found:
        a.track(line)
    return found


def summarise(verb: str, project: Project, moved: dict[int, int]) -> str:
    """The activity sentence for `{part_id: amount}` reserved or released."""
    if len(moved) == 1:
        ((part_id, amount),) = moved.items()
        part = PartType.objects.get(pk=part_id)
        what = f"{format_amount(amount, part.unit)} of {part.name}"
    else:
        what = f"{len(moved)} parts"
    return f"{verb} {what} for {project.name}"


def reserve(
    project: Project, part: PartType | None = None, quantity: int | None = None
) -> dict[int, int]:
    """Hold stock for the project; returns `{part_id: amount newly held}`.

    With `part` and `quantity`, hold exactly that or raise `InsufficientStock` (more than
    the line still needs is a `ProjectError`). Otherwise hold `min(still needed, available)`
    for that part's line, or for every line when `part` is None, so a short project simply
    holds less than it needs.
    """
    with transaction.atomic(), audit_action("project.reserve") as a:
        a.require_write()
        project = open_project(a, project)
        held: dict[int, int] = {}
        for line in _target_lines(a, project, part, quantity):
            needed = line.quantity - line.consumed - line.reserved
            if quantity is not None:
                if quantity > needed:
                    raise ProjectError(
                        f"the line needs only {needed} more, not {quantity}"
                    )
                amount = quantity
            else:
                part_row = line.part_type  # read in this transaction, one line per part
                amount = min(needed, part_row.on_hand - part_row.reserved)
            if amount > 0:
                hold(a, line, amount)
                held[line.part_type_id] = amount
        a.summary = summarise("Reserved", project, held)
        return held


def release(
    project: Project, part: PartType | None = None, quantity: int | None = None
) -> dict[int, int]:
    """Give back holds; returns `{part_id: amount released}`.

    With `part` and `quantity`, release exactly that (more than is held is a
    `ProjectError`). With `part` alone release that line's whole hold; with neither,
    every line's.
    """
    with transaction.atomic(), audit_action("project.release") as a:
        a.require_write()
        project = open_project(a, project)
        released: dict[int, int] = {}
        for line in _target_lines(a, project, part, quantity):
            if quantity is not None and quantity > line.reserved:
                raise ProjectError(f"only {line.reserved} is held, not {quantity}")
            amount = line.reserved if quantity is None else quantity
            if amount > 0:
                release_hold(a, line, amount)
                released[line.part_type_id] = amount
        a.summary = summarise("Released", project, released)
        return released
