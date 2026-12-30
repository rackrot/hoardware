"""Project lifecycle and BOM writes (PLAN 2.4, 2.5, S7).

Every public function is one `transaction.atomic()` that refuses a read-only actor first,
re-reads the rows it works on and tracks them before mutating. Counters move with guarded
single-statement `F()` updates (`inventory.services.stock._guarded_update`): a CHECK
violation becomes a service error and nothing is written.

`hold` and `release_hold` are the only code that changes `ProjectLine.reserved` and
`PartType.reserved`; `reservations.py` and the lifecycle below build on them. `set_status`
lives here, not in `reservations.py`, so the dependency runs one way.
"""

from collections.abc import Iterable

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from audit.recorder import AuditAction, audit_action
from inventory.models import PartType, StockItem

# Deliberate shared contract: these private helpers are the guarded-update primitives this
# module reuses. Renaming them in inventory/services/stock.py requires updating this file.
from inventory.services.stock import (
    HOLDING_STATUSES,
    InsufficientStock,
    _add_to_item,
    _fresh_part,
    _guarded_update,
)
from inventory.units import MAX_QUANTITY, format_amount
from projects.models import Consumption, Project, ProjectLine

Status = Project.Status

TRANSITIONS: dict[str, set[str]] = {
    Status.PLANNED: {Status.ACTIVE, Status.DONE, Status.CANCELLED},
    Status.ACTIVE: {Status.PLANNED, Status.DONE, Status.CANCELLED},
}


class ProjectError(Exception):
    """A project change was refused; nothing was written."""


class InvalidTransition(ProjectError):
    pass


class ShortfallError(ProjectError):
    """Done needs more stock than exists. `shortfalls` lists `(part, missing)` for every
    short line."""

    def __init__(self, shortfalls: list[tuple[PartType, int]]) -> None:
        self.shortfalls = shortfalls
        missing = ", ".join(
            f"{part.name}: {format_amount(amount, part.unit)} missing"
            for part, amount in shortfalls
        )
        super().__init__(f"not enough stock to complete the project ({missing})")


def check_quantity(value: int, name: str = "quantity") -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProjectError(f"{name} must be an integer in base units")
    if not 1 <= value <= MAX_QUANTITY:
        raise ProjectError(f"{name} must be between 1 and {MAX_QUANTITY}")


def open_project(a: AuditAction, project: Project) -> Project:
    """The project re-read inside the transaction and tracked; refused once done or cancelled."""
    project = Project.objects.get(pk=project.pk)
    if project.status not in HOLDING_STATUSES:
        raise ProjectError(f"project is {project.status}; it can no longer be edited")
    a.track(project)
    return project


def hold(a: AuditAction, line: ProjectLine, amount: int) -> None:
    """Reserve `amount` more for a freshly read, tracked `line`; `InsufficientStock` if the
    part has less available. Call only for planned or active projects."""
    part = _fresh_part(a, line.part_type_id)

    def short() -> InsufficientStock:
        free = format_amount(part.on_hand - part.reserved, part.unit)
        return InsufficientStock(f"{part.name}: only {free} available")

    def over_need() -> ProjectError:
        return ProjectError(f"{part.name}: the hold would exceed what the line needs")

    _guarded_update(
        PartType.objects.filter(pk=part.pk), short, reserved=F("reserved") + amount
    )
    _guarded_update(
        ProjectLine.objects.filter(pk=line.pk),
        over_need,
        reserved=F("reserved") + amount,
    )


def release_hold(a: AuditAction, line: ProjectLine, amount: int) -> None:
    """Give back `amount` of a freshly read, tracked line's hold."""
    part = _fresh_part(a, line.part_type_id)

    def drift() -> ProjectError:
        return ProjectError(
            f"{part.name}: the hold counters disagree; run verify_stock"
        )

    _guarded_update(
        PartType.objects.filter(pk=part.pk), drift, reserved=F("reserved") - amount
    )
    _guarded_update(
        ProjectLine.objects.filter(pk=line.pk), drift, reserved=F("reserved") - amount
    )


def create_project(
    name: str,
    lines: Iterable[tuple[PartType, int]],
    description: str = "",
    status: str = Status.PLANNED,
) -> Project:
    """Create a project with its BOM `lines` as `(part, quantity)` pairs. Holds nothing."""
    lines = list(lines)
    with transaction.atomic(), audit_action("project.create") as a:
        a.require_write()
        name = name.strip()
        if not 1 <= len(name) <= Project._meta.get_field("name").max_length:
            raise ProjectError("name must be 1 to 200 characters")
        if status not in HOLDING_STATUSES:
            raise ProjectError("a new project must be planned or active")
        part_ids = [part.pk for part, _ in lines]
        if len(set(part_ids)) != len(part_ids):
            raise ProjectError("a part can appear only once in a bill of materials")
        for _, quantity in lines:
            check_quantity(quantity)
        project = Project.objects.create(
            name=name, description=description, status=status
        )
        a.created(project)
        for part, quantity in lines:
            line = ProjectLine.objects.create(
                project=project,
                part_type=_existing_part(part),
                quantity=quantity,
            )
            a.created(line)
        a.summary = f"Created project {name} with {len(lines)} line(s)"
        return project


def update_project(
    project: Project, name: str | None = None, description: str | None = None
) -> Project:
    """Change the name and/or description. Allowed in any status: it moves no stock."""
    with transaction.atomic(), audit_action("project.update") as a:
        a.require_write()
        project = Project.objects.get(pk=project.pk)
        a.track(project)
        name = project.name if name is None else name.strip()
        description = project.description if description is None else description
        if (name, description) == (project.name, project.description):
            return project  # no-op: nothing to write, and no new updated_at to audit
        project.name, project.description = name, description
        project.full_clean()
        project.save(update_fields=["name", "description", "updated_at"])
        a.summary = f"Updated project {project.name}"
        return project


def _existing_part(part: PartType) -> PartType:
    try:
        part = PartType.objects.get(pk=part.pk)
    except PartType.DoesNotExist:
        raise ProjectError("that part does not exist") from None
    if part.is_tool:
        raise ProjectError(f"{part.name} is a tool; a project cannot use it up")
    return part


def set_line(project: Project, part: PartType, quantity: int) -> ProjectLine:
    """Create or update the BOM line for `part`. Lowering it below the hold releases the
    excess in the same transaction; it cannot go below what is already consumed."""
    with transaction.atomic(), audit_action("project.set_line") as a:
        a.require_write()
        check_quantity(quantity)
        project = open_project(a, project)
        part = _existing_part(part)
        line = ProjectLine.objects.filter(project=project, part_type=part).first()
        if line is None:
            line = ProjectLine.objects.create(
                project=project, part_type=part, quantity=quantity
            )
            a.created(line)
            a.summary = f"Added {part.name} to {project.name}"
            return line
        if quantity == line.quantity:
            return line  # nothing to write, and no activity entry
        if quantity < line.consumed:
            raise ProjectError(
                f"{part.name}: {line.consumed} is already consumed, so the line "
                f"cannot go below that"
            )
        a.track(line)
        excess = line.reserved + line.consumed - quantity
        if excess > 0:
            release_hold(a, line, excess)
        line.quantity = quantity
        line.save(update_fields=["quantity", "updated_at"])
        shown = format_amount(quantity, part.unit)
        a.summary = f"Set {part.name} in {project.name} to {shown}"
        line.refresh_from_db()
        return line


def remove_line(project: Project, part: PartType) -> None:
    """Drop the BOM line for `part`, releasing its hold."""
    with transaction.atomic(), audit_action("project.remove_line") as a:
        a.require_write()
        project = open_project(a, project)
        line = ProjectLine.objects.filter(project=project, part_type_id=part.pk).first()
        if line is None:
            raise ProjectError("the project has no line for that part")
        a.track(line)
        if line.reserved:
            release_hold(a, line, line.reserved)
        a.deleted(line)
        line.delete()
        a.summary = f"Removed {line.part_type.name} from {project.name}"


def _draw_down(
    a: AuditAction, line: ProjectLine, part: PartType, quantity: int
) -> None:
    """Take exactly `quantity` from the part's rows, smallest first, one `Consumption` each."""
    remaining = quantity
    items = StockItem.objects.filter(part_type_id=part.pk, quantity__gt=0).order_by(
        "quantity", "id"
    )
    for item in list(items):
        take = min(item.quantity, remaining)
        a.track(item)
        _add_to_item(item.pk, -take)
        a.created(Consumption.objects.create(line=line, stock_item=item, quantity=take))
        remaining -= take
        if remaining == 0:
            return
    raise RuntimeError(f"{part.name}: stock rows hold less than PartType.on_hand")


def _consume_line(a: AuditAction, line: ProjectLine, held: int, consume: int) -> None:
    """Draw `consume` down and convert the line's `held` into consumption, with one
    counter statement per row so no CHECK is ever transiently violated."""
    part = line.part_type
    a.track(line)
    a.track(part)
    _draw_down(a, line, part, consume)
    changed = InsufficientStock(f"{part.name}: stock changed while completing")
    _guarded_update(
        PartType.objects.filter(pk=part.pk),
        lambda: changed,
        on_hand=F("on_hand") - consume,
        reserved=F("reserved") - held,
    )
    _guarded_update(
        ProjectLine.objects.filter(pk=line.pk),
        lambda: changed,
        reserved=0,
        consumed=F("consumed") + consume,
    )


def _complete(a: AuditAction, project: Project, allow_partial: bool) -> None:
    """Convert holds to consumption for every line, all or nothing (PLAN 2.4)."""
    lines = ProjectLine.objects.filter(project=project).select_related("part_type")
    plan: list[tuple[ProjectLine, int, int]] = []  # (line, held, consume)
    shortfalls: list[tuple[PartType, int]] = []
    for line in lines.order_by("id"):
        part = line.part_type
        outstanding = line.quantity - line.consumed
        held = line.reserved
        missing_hold = outstanding - held
        free = part.on_hand - part.reserved
        if missing_hold <= free:
            topup = missing_hold
        elif allow_partial:
            topup = free
        else:
            shortfalls.append((part, missing_hold - free))
            continue
        plan.append((line, held, held + topup))
    if shortfalls:
        raise ShortfallError(shortfalls)

    for line, held, consume in plan:
        if consume:
            _consume_line(a, line, held, consume)


def _cancel(a: AuditAction, project: Project) -> None:
    for line in ProjectLine.objects.filter(project=project, reserved__gt=0):
        a.track(line)
        release_hold(a, line, line.reserved)


def set_status(
    project: Project, new_status: str, *, allow_partial: bool = False
) -> Project:
    """Move a project along the lifecycle (PLAN 2.5).

    Done consumes in one transaction: a shortfall on any line raises `ShortfallError`
    listing every short part and writes nothing, unless `allow_partial` consumes what the
    hold plus the free stock covers. Cancelled releases the holds. Done and cancelled are
    terminal.
    """
    action = {Status.DONE: "project.complete", Status.CANCELLED: "project.cancel"}.get(
        new_status, "project.status"
    )
    with transaction.atomic(), audit_action(action) as a:
        a.require_write()
        project = Project.objects.get(pk=project.pk)
        if new_status not in TRANSITIONS.get(project.status, set()):
            raise InvalidTransition(
                f"a {project.status} project cannot become {new_status}"
            )
        a.track(project)
        if new_status == Status.DONE:
            _complete(a, project, allow_partial)
            project.completed_at = timezone.now()
        elif new_status == Status.CANCELLED:
            _cancel(a, project)
        project.status = new_status
        project.save(update_fields=["status", "completed_at", "updated_at"])
        a.summary = f"Project {project.name} is now {new_status}"
        return project
