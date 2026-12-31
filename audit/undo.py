"""Undo engine (docs/PLAN.md 2.6): revert one audit event in one all-or-nothing transaction.

`undo(event)` first computes the whole inverse (collecting every conflict), then applies it
with one UPDATE per row in reverse order of first touch, then writes an `undo` event through
the recorder so the undo is itself undoable. Any failure raises `UndoConflict` and the
transaction rolls back, so nothing is half-applied.
"""

from dataclasses import dataclass, field
from typing import Any

from django.apps import apps
from django.conf import settings
from django.contrib.admin.utils import NestedObjects
from django.core.exceptions import SuspiciousOperation, ValidationError
from django.core.files.storage import default_storage
from django.db import IntegrityError, connection, models, transaction
from django.db.models import F, Max, ProtectedError, Q, RestrictedError
from django.db.models.fields.files import FileField
from django.utils import timezone

from audit.models import AuditChange, AuditEvent
from audit.recorder import audit_action, snapshot
from inventory import attributes as attribute_rules
from inventory.models import (
    AttributeDefinition,
    Checkout,
    KitItem,
    Location,
    MaintenanceTask,
    PartPhoto,
    PartType,
    StockItem,
    TaskSupply,
)
from inventory.services.catalog import (
    container_problems,
    has_jobs,
    has_kit,
    has_tools_out,
    tool_problems,
)
from inventory.services.stock import HOLDING_STATUSES, out_quantity, recompute
from projects.models import Project, ProjectLine
from shopping.models import ShoppingTick

# Counters that revert by delta, so unrelated later changes to the same counter do not
# conflict. Keyed by model label, never by bare field name: `ProjectLine.quantity` (BOM
# demand) is not a counter and reverts by compare-and-set like every other field.
DELTA_FIELDS: dict[str, set[str]] = {
    "inventory.StockItem": {"quantity"},
    "inventory.PartType": {"on_hand", "reserved"},
    "projects.ProjectLine": {"reserved", "consumed"},
}

Op = AuditChange.Op


# What a hand-edited or corrupt snapshot can raise while it is parsed or compared.
_CORRUPT = (ValidationError, ValueError, TypeError, KeyError, SuspiciousOperation)


class UndoError(Exception):
    """An undo was refused; nothing was written."""


class UndoConflict(UndoError):
    """The inverse cannot be applied cleanly. `conflicts` lists the rows and reasons."""

    def __init__(self, conflicts: list[str]) -> None:
        self.conflicts = conflicts
        super().__init__("; ".join(conflicts))


class AlreadyUndone(UndoError):
    pass


@dataclass
class _Step:
    kind: (
        str  # "update", "delete" (reverting a create) or "create" (reverting a delete)
    )
    label: str  # "inventory.StockItem #3", for messages
    model: type[models.Model]
    obj: models.Model
    values: dict[str, Any] = field(default_factory=dict)  # set outright
    deltas: dict[str, int] = field(default_factory=dict)  # added with F()
    result: dict[str, Any] = field(default_factory=dict)  # row as it will be left live


def _volatile(f: models.Field) -> bool:
    """`auto_now` timestamps change on every save, so they are never a conflict."""
    return bool(getattr(f, "auto_now", False))


def _fields(model: type[models.Model]) -> dict[str, models.Field]:
    return {f.attname: f for f in model._meta.concrete_fields}


def _undo_create(
    change: AuditChange,
    model: type[models.Model],
    label: str,
    created: set[tuple[str, str]],
    conflicts: list[str],
) -> _Step | None:
    """Revert a create by deleting the row, if nothing has touched or depended on it."""
    row = model._base_manager.filter(pk=change.object_id).first()
    if row is None:
        conflicts.append(f"{label}: already gone")
        return None
    fields = _fields(model)
    current = snapshot(row)
    changed = [
        name
        for name, value in (change.after or {}).items()
        if name in fields and not _volatile(fields[name]) and current[name] != value
    ]
    if changed:
        conflicts.append(
            f"{label}: changed since it was created ({', '.join(changed)})"
        )
        return None
    collector = NestedObjects(using="default")
    collector.collect([row])
    dependants = {
        f"{obj._meta.label} #{obj.pk}"
        for objs in (*collector.model_objs.values(), collector.protected)
        for obj in objs
        if (obj._meta.label, str(obj.pk)) not in created
        and not isinstance(obj, ShoppingTick)  # a disposable mark, not work
    }
    if dependants:
        conflicts.append(
            f"{label}: later work depends on it ({', '.join(sorted(dependants))})"
        )
        return None
    return _Step("delete", label, model, row)


def _undo_delete(
    change: AuditChange,
    model: type[models.Model],
    label: str,
    conflicts: list[str],
) -> _Step | None:
    """Revert a delete by re-creating the row with its original pk and values."""
    if model._base_manager.filter(pk=change.object_id).exists():
        conflicts.append(f"{label}: a row with that id exists again")
        return None
    fields = _fields(model)
    before = change.before or {}
    unknown = sorted(set(before) - set(fields))
    if unknown:
        conflicts.append(f"{label}: schema changed ({', '.join(unknown)})")
        return None
    try:
        values = {name: fields[name].to_python(v) for name, v in before.items()}
    except _CORRUPT as exc:
        conflicts.append(f"{label}: the recorded values are unusable ({exc})")
        return None
    return _Step("create", label, model, model(**values), result=before)


def _undo_update(
    change: AuditChange,
    model: type[models.Model],
    label: str,
    conflicts: list[str],
) -> _Step | None:
    try:
        return _plan_update(change, model, label, conflicts)
    except _CORRUPT as exc:
        conflicts.append(f"{label}: the recorded values are unusable ({exc})")
        return None


def _plan_update(
    change: AuditChange,
    model: type[models.Model],
    label: str,
    conflicts: list[str],
) -> _Step | None:
    row = model._base_manager.filter(pk=change.object_id).first()
    if row is None:
        conflicts.append(f"{label}: no longer exists")
        return None
    fields = _fields(model)
    current = snapshot(row)
    before, after = change.before or {}, change.after or {}
    delta_fields = DELTA_FIELDS.get(change.model, set())
    step = _Step("update", label, model, row, result=dict(current))
    problems: list[str] = []
    for name in after:
        if name not in fields:
            problems.append(f"{name} no longer exists")
        elif name in delta_fields:
            step.deltas[name] = -(after[name] - before[name])
            step.result[name] = current[name] + step.deltas[name]
        elif _volatile(fields[name]):
            step.values[name] = timezone.now()
        elif current[name] != after[name]:
            problems.append(
                f"{name} is {current[name]!r}, expected {after[name]!r} "
                f"(it was changed after this event)"
            )
        else:
            step.values[name] = fields[name].to_python(before[name])
            step.result[name] = before[name]
    if problems:
        conflicts.append(f"{label}: {'; '.join(problems)}")
        return None
    return step


def _file_exists(name: object) -> bool:
    try:
        return default_storage.exists(name)
    except (
        _CORRUPT
    ):  # e.g. a "../" name: storage refuses it, so it is not a usable file
        return False


def _missing_files(step: _Step) -> list[str]:
    """Files named by the row this step leaves live that are not in storage."""
    return [
        str(name)
        for f in step.model._meta.concrete_fields
        if isinstance(f, FileField)
        and (name := step.result.get(f.attname))
        and not _file_exists(name)
    ]


def _plan(event: AuditEvent) -> list[_Step]:
    """The whole inverse, last-touched row first, or `UndoConflict` listing every problem."""
    changes = list(event.changes.order_by("seq"))
    created = {(c.model, c.object_id) for c in changes if c.op == Op.CREATE}
    steps: list[_Step] = []
    conflicts: list[str] = []
    for change in reversed(changes):
        label = f"{change.model} #{change.object_id}"
        try:
            model = apps.get_model(change.model)
        except LookupError:
            conflicts.append(f"{label}: model no longer exists")
            continue
        match change.op:
            case Op.CREATE:
                step = _undo_create(change, model, label, created, conflicts)
            case Op.DELETE:
                step = _undo_delete(change, model, label, conflicts)
            case _:
                step = _undo_update(change, model, label, conflicts)
        if step is None:
            continue
        if step.kind != "delete":
            conflicts.extend(
                f"{label}: file missing: {n}" for n in _missing_files(step)
            )
        steps.append(step)
    if conflicts:
        raise UndoConflict(conflicts)
    return steps


def _restore_timestamps(step: _Step) -> None:
    """`save()` stamps `auto_now(_add)` fields with now; put the recorded values back."""
    fields = _fields(step.model)
    recorded = {
        name: fields[name].to_python(value)
        for name, value in step.result.items()
        if getattr(fields[name], "auto_now_add", False)
    }
    if recorded:
        step.model._base_manager.filter(pk=step.obj.pk).update(**recorded)


def _apply(a, steps: list[_Step]) -> None:
    for step in steps:
        try:
            match step.kind:
                case "update":
                    a.track(step.obj)
                    updates = {**step.values}
                    updates.update({n: F(n) + d for n, d in step.deltas.items()})
                    step.model._base_manager.filter(pk=step.obj.pk).update(**updates)
                    if "container_size" in updates:  # see catalog.update_part_type
                        ShoppingTick.objects.filter(part_id=step.obj.pk).delete()
                case "delete":
                    a.deleted(step.obj)
                    step.obj.delete()
                case _:
                    step.obj.save(force_insert=True)
                    _restore_timestamps(step)
                    a.created(step.obj)
        except (IntegrityError, ProtectedError, RestrictedError) as exc:
            raise UndoConflict([f"{step.label}: {exc}"]) from exc
    tables = sorted({s.model._meta.db_table for s in steps})
    try:
        connection.check_constraints(table_names=tables)  # FK checks are deferred
    except IntegrityError as exc:
        raise UndoConflict([f"a restored row points at a missing row: {exc}"]) from exc


def _stock_drift(steps: list[_Step]) -> list[str]:
    """Counter drift the CHECKs cannot see (PLAN 2.4 invariant 2), for the parts touched."""
    part_ids: set[int] = set()
    line_ids: set[int] = set()
    for step in steps:
        match step.obj:
            case PartType():
                part_ids.add(step.obj.pk)
            case ProjectLine():
                part_ids.add(step.obj.part_type_id)
                line_ids.add(step.obj.pk)
            case Project():
                lines = ProjectLine.objects.filter(project_id=step.obj.pk)
                part_ids.update(lines.values_list("part_type_id", flat=True))
                line_ids.update(lines.values_list("pk", flat=True))
            case StockItem():
                part_ids.add(step.obj.part_type_id)
    problems = []
    for part in PartType.objects.filter(pk__in=part_ids):
        actual = recompute(part)
        if (part.on_hand, part.reserved) != actual:
            problems.append(
                f"{part.name}: stock counters would disagree with the rows "
                f"(cached {part.on_hand}/{part.reserved}, rows {actual[0]}/{actual[1]})"
            )
    stale = (
        ProjectLine.objects.filter(pk__in=line_ids, reserved__gt=0)
        .exclude(project__status__in=HOLDING_STATUSES)
        .select_related("project", "part_type")
    )
    problems.extend(
        f"{line.part_type.name}: it would hold stock for the "
        f"{line.project.status} project {line.project.name}"
        for line in stale
    )
    return problems


def _part_ids(obj: models.Model) -> list[int]:
    """The parts a row belongs to."""
    match obj:
        case PartType():
            return [obj.pk]
        case Project():
            lines = ProjectLine.objects.filter(project_id=obj.pk)
            return list(lines.values_list("part_type_id", flat=True))
        case TaskSupply():
            return [obj.part_id]
        case MaintenanceTask() | Checkout() | KitItem():
            rows = StockItem.objects.filter(pk=obj.stock_item_id)
            return list(rows.values_list("part_type_id", flat=True))
        case _:
            return [obj.part_type_id]


def _broken_rules(steps: list[_Step]) -> dict[tuple, str]:
    """Service rules currently broken around the rows in `steps`, keyed by the offence.

    Evaluated before and after applying, so that only what the undo introduces counts.
    """
    part_ids: set[int] = set()
    category_ids: set[int] = set()
    photo_part_ids: set[int] = set()
    tool_part_ids: set[int] = set()  # whose tool rules the undo could break
    row_ids: set[int] = set()  # stock rows that could end up below what is out
    for step in steps:
        match step.obj:
            case (
                PartType()
                | StockItem()
                | ProjectLine()
                | Project()
                | MaintenanceTask()
                | TaskSupply()
                | Checkout()
                | KitItem()
            ):
                tool_part_ids.update(_part_ids(step.obj))
        match step.obj:
            case StockItem():
                row_ids.add(step.obj.pk)
            case Checkout():
                row_ids.add(step.obj.stock_item_id)
        match step.obj:
            case PartType() if step.kind != "delete":
                part_ids.add(step.obj.pk)
            case AttributeDefinition() if step.kind != "delete":
                category_ids.add(step.obj.category_id)
            case PartPhoto():
                photo_part_ids.add(step.obj.part_type_id)
    broken: dict[tuple, str] = {}
    parts = PartType.objects.filter(
        Q(pk__in=part_ids) | Q(category_id__in=category_ids)
    )
    for part in parts.prefetch_related("category__attribute_definitions"):
        for defn in part.category.attribute_definitions.all():
            value = part.attributes.get(defn.key)
            if value is not None and not attribute_rules.is_stored_form(defn, value):
                broken["attribute", part.pk, defn.key, repr(value)] = (
                    f"{part.name}: {value!r} would not be a valid {defn.label}"
                )
    for part in PartType.objects.filter(pk__in=tool_part_ids, is_tool=True):
        for problem in tool_problems(
            part, unit=part.unit, tracked_individually=part.tracked_individually
        ):
            broken["tool", part.pk, problem] = f"{part.name}: {problem}"
    for part in PartType.objects.filter(pk__in=part_ids):
        for problem in container_problems(part):
            broken["container", part.pk, problem] = f"{part.name}: {problem}"
    for part in PartType.objects.filter(pk__in=tool_part_ids, is_tool=False):
        if has_jobs(part):
            broken["job", part.pk] = (
                f"{part.name}: it has maintenance jobs, so it stays a tool"
            )
        if has_tools_out(part):
            broken["checkout", part.pk] = (
                f"{part.name}: units are taken out, so it stays a tool"
            )
        if has_kit(part):
            broken["kit", part.pk] = (
                f"{part.name}: it has a contents list, so it stays a tool"
            )
    for item in StockItem.objects.filter(pk__in=row_ids).select_related("part_type"):
        if (out := out_quantity(item.pk)) > item.quantity:
            broken["out", item.pk] = (
                f"{item.part_type.name}: {out} would be out of a row that holds "
                f"{item.quantity}"
            )
        full = item.initial_quantity
        if item.part_type.container_size and full is not None and item.quantity > full:
            broken["full", item.pk] = (
                f"{item.part_type.name}: it would hold more than a full one"
            )
    for part in PartType.objects.filter(pk__in=photo_part_ids):
        live = part.photos.filter(removed_at__isnull=True).count()
        for n in range(settings.HOARDWARE_PHOTO_MAX_PER_PART, live):
            broken["photo", part.pk, n] = (
                f"{part.name}: it would exceed the photo limit"
            )
    if any(isinstance(step.obj, Location) for step in steps):
        # `Location.path` is trusted by the tree and the move form; a path that matches
        # its parent's also rules out a parent cycle.
        for loc in Location.objects.select_related("parent"):
            parent_path = loc.parent.path if loc.parent else "/"
            if loc.path != f"{parent_path}{loc.pk}/":
                broken["location", loc.pk, loc.parent_id, loc.path, parent_path] = (
                    f"{loc.name}: the location tree changed after this event"
                )
    return broken


def _newly_locked(steps: list[_Step]) -> list[str]:
    """A rule about the change itself, not the resulting rows (catalog's locked fields)."""
    return [
        f"{step.obj.name}: unit and tracking are locked once stock exists"
        for step in steps
        if isinstance(step.obj, PartType)
        and "tracked_individually" in step.values
        and StockItem.objects.filter(part_type_id=step.obj.pk).exists()
    ]


def _unit_changes() -> models.QuerySet[AuditChange]:
    return AuditChange.objects.filter(
        model="inventory.PartType", op=Op.UPDATE, before__has_key="unit"
    )


def _converted_since(event: AuditEvent, steps: list[_Step]) -> list[str]:
    """Parts in `steps` whose unit changed after `event`: the recorded amounts, and any row
    this would bring back, are in the old unit and no other check would notice."""
    part_ids = {
        str(pk)
        for step in steps
        if isinstance(
            step.obj, PartType | Project | ProjectLine | StockItem | TaskSupply
        )
        for pk in _part_ids(step.obj)
    }
    changed = _unit_changes().filter(event_id__gt=event.pk, object_id__in=part_ids)
    # A list, not a subquery: PostgreSQL will not compare an id with the audit's text.
    ids = list(changed.values_list("object_id", flat=True))
    return [
        f"{part.name}: its unit changed after this event, so it cannot be undone"
        for part in PartType.objects.filter(pk__in=ids)
    ]


def undo(event: AuditEvent) -> AuditEvent:
    """Revert `event`; returns the new `undo` event. Raises `PermissionDenied` for a
    read-only actor, `AlreadyUndone`, or `UndoConflict`."""
    with transaction.atomic():
        # The write lock is held from BEGIN (PLAN 2.4), so this read and the writes below
        # are serialized with any competing undo.
        floor = AuditEvent.objects.aggregate(m=Max("id"))["m"] or 0
        with audit_action("undo", "") as a:
            a.require_write()
            event = AuditEvent.objects.get(pk=event.pk)
            if event.undone_at is not None:
                raise AlreadyUndone(f"event {event.pk} was already undone")
            if _unit_changes().filter(event_id=event.pk).exists():
                raise UndoConflict(
                    ["a unit change cannot be undone; change the unit back instead"]
                )
            steps = _plan(event)
            if converted := _converted_since(event, steps):
                raise UndoConflict(converted)
            a.summary = f"Undid {event.action}: {event.summary}".strip()[:500]
            broken_before = _broken_rules(steps)
            _apply(a, steps)
            problems = _stock_drift(steps) + _newly_locked(steps)
            problems += [
                message
                for key, message in _broken_rules(steps).items()
                if key not in broken_before
            ]
            if problems:
                raise UndoConflict(problems)
        undo_event = AuditEvent.objects.filter(id__gt=floor).order_by("id").first()
        if undo_event is None:
            raise UndoConflict(["undoing this event would change nothing"])
        AuditEvent.objects.filter(pk=undo_event.pk).update(undoes=event)
        AuditEvent.objects.filter(pk=event.pk).update(
            undone_at=timezone.now(), undone_by=undo_event
        )
        undo_event.undoes = event
        return undo_event
