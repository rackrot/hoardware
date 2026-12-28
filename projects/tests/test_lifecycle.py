import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from audit.context import ActorContext, use_actor
from audit.models import AuditEvent
from inventory.models import StockItem
from inventory.services.stock import InsufficientStock
from inventory.tests.factories import make_part
from inventory.units import MAX_QUANTITY
from projects.models import Consumption, Project, ProjectLine
from projects.services import projects as service
from projects.services import reservations
from projects.services.projects import (
    InvalidTransition,
    ProjectError,
    ShortfallError,
)
from projects.tests.helpers import counters, planned, stocked, verify_clean

pytestmark = pytest.mark.django_db


def line_of(project, part) -> ProjectLine:
    return ProjectLine.objects.get(project=project, part_type=part)


def remaining(part) -> list[int]:
    """Row quantities, smallest first (rows keep their identity, depleted ones stay at 0)."""
    return sorted(
        StockItem.objects.filter(part_type=part).values_list("quantity", flat=True)
    )


# create_project


def test_create_project_writes_project_and_lines_in_one_audit_event() -> None:
    first, second = stocked(5), stocked(5)

    project = service.create_project("Robot", [(first, 3), (second, 2)], "A robot")

    project.refresh_from_db()
    assert (project.name, project.description, project.status) == (
        "Robot",
        "A robot",
        "planned",
    )
    assert sorted(project.lines.values_list("quantity", "reserved", "consumed")) == [
        (2, 0, 0),
        (3, 0, 0),
    ]
    assert counters(first) == (5, 0)  # creating holds nothing
    (event,) = AuditEvent.objects.filter(action="project.create")
    assert {c.model for c in event.changes.all()} == {
        "projects.Project",
        "projects.ProjectLine",
    }
    verify_clean()


def test_create_project_can_start_active() -> None:
    assert service.create_project("Robot", [], status="active").status == "active"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "  "},
        {"name": "x" * 201},
        {"status": "done"},
        {"status": "cancelled"},
        {"lines": "dup"},
        {"lines": "zero"},
        {"lines": "huge"},
        {"lines": "float"},
    ],
)
def test_create_project_validates_and_writes_nothing(kwargs) -> None:
    part = stocked(5)
    lines = {
        "dup": [(part, 1), (part, 2)],
        "zero": [(part, 0)],
        "huge": [(part, MAX_QUANTITY + 1)],
        "float": [(part, 1.5)],
    }.get(kwargs.get("lines"), [(part, 1)])
    args = {"name": "Robot", "status": "planned"} | {
        k: v for k, v in kwargs.items() if k != "lines"
    }

    with pytest.raises(ProjectError):
        service.create_project(args.pop("name"), lines, **args)

    assert not Project.objects.exists()
    assert not ProjectLine.objects.exists()


# set_line, remove_line


def test_set_line_adds_then_updates_a_line() -> None:
    part = stocked(10)
    project = planned()

    service.set_line(project, part, 4)
    line = service.set_line(project, part, 6)

    assert (line_of(project, part).quantity, project.lines.count()) == (6, 1)
    assert line.quantity == 6


def test_lowering_a_line_below_its_hold_releases_the_excess() -> None:
    part = stocked(10)
    project = planned((part, 8))
    reservations.reserve(project)
    AuditEvent.objects.all().delete()

    service.set_line(project, part, 5)
    assert (line_of(project, part).quantity, line_of(project, part).reserved) == (5, 5)
    assert counters(part) == (10, 5)

    service.set_line(project, part, 2)
    assert (line_of(project, part).quantity, line_of(project, part).reserved) == (2, 2)
    assert counters(part) == (10, 2)
    assert AuditEvent.objects.filter(action="project.set_line").count() == 2
    verify_clean()


def test_raising_a_line_keeps_the_hold() -> None:
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)

    service.set_line(project, part, 9)

    assert (line_of(project, part).quantity, line_of(project, part).reserved) == (9, 4)
    assert counters(part) == (10, 4)
    verify_clean()


@pytest.mark.parametrize("quantity", [0, -1, MAX_QUANTITY + 1, 1.5, True])
def test_set_line_rejects_bad_quantities(quantity) -> None:
    part = stocked(10)
    project = planned((part, 4))

    with pytest.raises(ProjectError):
        service.set_line(project, part, quantity)

    assert line_of(project, part).quantity == 4
    verify_clean()


def test_remove_line_releases_its_hold_and_deletes_it() -> None:
    kept, dropped = stocked(10), stocked(10)
    project = planned((kept, 4), (dropped, 6))
    reservations.reserve(project)

    service.remove_line(project, dropped)

    assert list(project.lines.values_list("part_type", flat=True)) == [kept.pk]
    assert counters(dropped) == (10, 0)
    assert counters(kept) == (10, 4)
    verify_clean()


def test_remove_line_for_an_unknown_part_is_refused() -> None:
    project = planned((stocked(1), 1))

    with pytest.raises(ProjectError):
        service.remove_line(project, stocked(1))

    assert project.lines.count() == 1
    verify_clean()


# transitions


@pytest.mark.parametrize(
    ("start", "target"),
    [
        ("planned", "active"),
        ("planned", "done"),
        ("planned", "cancelled"),
        ("active", "planned"),
        ("active", "done"),
        ("active", "cancelled"),
    ],
)
def test_allowed_transitions(start, target) -> None:
    project = planned((stocked(2), 1), status=start)

    result = service.set_status(project, target)

    assert result.status == target
    assert Project.objects.get(pk=project.pk).status == target
    verify_clean()


@pytest.mark.parametrize(
    ("start", "target"),
    [
        ("planned", "planned"),
        ("active", "active"),
        ("planned", "bogus"),
        ("done", "planned"),
        ("done", "active"),
        ("done", "cancelled"),
        ("cancelled", "planned"),
        ("cancelled", "active"),
        ("cancelled", "done"),
    ],
)
def test_forbidden_transitions(start, target) -> None:
    part = stocked(5)
    project = planned((part, 1), status="active" if start == "active" else "planned")
    if start in ("done", "cancelled"):
        service.set_status(project, start)
    before = Project.objects.get(pk=project.pk)

    with pytest.raises(InvalidTransition):
        service.set_status(project, target)

    assert Project.objects.get(pk=project.pk).status == before.status
    verify_clean()


def test_planned_and_active_both_hold_stock() -> None:
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)

    service.set_status(project, "active")
    assert counters(part) == (10, 4)
    service.set_status(project, "planned")
    assert counters(part) == (10, 4)
    verify_clean()


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_terminal_projects_refuse_every_edit(status) -> None:
    part, other = stocked(10), stocked(10)
    project = planned((part, 4))
    service.set_status(project, status)
    before = list(project.lines.values_list("quantity", "reserved", "consumed"))

    with pytest.raises(ProjectError):
        service.set_line(project, part, 2)
    with pytest.raises(ProjectError):
        service.set_line(project, other, 2)
    with pytest.raises(ProjectError):
        service.remove_line(project, part)

    assert list(project.lines.values_list("quantity", "reserved", "consumed")) == before
    verify_clean()


# done: consume algorithm


def test_done_consumes_from_the_smallest_rows_first_and_records_each_draw() -> None:
    part = stocked(5, 2, 8, tracked_individually=True)
    project = planned((part, 9))
    reservations.reserve(project, part, 6)

    service.set_status(project, "done")

    # held 6 plus a top-up of 3 from the 9 free: rows 2, 5, 8 are drawn 2, 5, 2
    assert remaining(part) == [0, 0, 6]
    draws = list(
        Consumption.objects.filter(line=line_of(project, part))
        .order_by("id")
        .values_list("stock_item__quantity", "quantity")
    )
    assert draws == [(0, 2), (0, 5), (6, 2)]
    assert sum(q for _, q in draws) == 9
    line = line_of(project, part)
    assert (line.reserved, line.consumed) == (0, 9)
    assert counters(part) == (6, 0)
    done = Project.objects.get(pk=project.pk)
    assert done.status == "done"
    assert done.completed_at is not None
    verify_clean()


def test_done_breaks_ties_by_id() -> None:
    part = stocked(3, 3)
    project = planned((part, 4))

    service.set_status(project, "done")

    first, second = StockItem.objects.filter(part_type=part).order_by("id")
    assert (first.quantity, second.quantity) == (0, 2)
    verify_clean()


def test_done_on_a_fully_reserved_part_leaves_nothing_held() -> None:
    part = stocked(5)
    project = planned((part, 5))
    reservations.reserve(project)
    assert counters(part) == (5, 5)  # on_hand == reserved

    service.set_status(project, "done")

    assert counters(part) == (0, 0)
    verify_clean()


def test_done_leaves_other_projects_holds_untouched() -> None:
    part = stocked(10)
    finishing, waiting = planned((part, 4), name="A"), planned((part, 3), name="B")
    reservations.reserve(finishing)
    reservations.reserve(waiting)

    service.set_status(finishing, "done")

    assert counters(part) == (6, 3)
    assert line_of(waiting, part).reserved == 3
    verify_clean()


def test_done_tops_up_the_hold_from_free_stock_without_persisting_a_reservation() -> (
    None
):
    part = stocked(10)
    project = planned((part, 7))
    reservations.reserve(project, part, 2)

    service.set_status(project, "done")

    assert counters(part) == (3, 0)
    assert sum(Consumption.objects.values_list("quantity", flat=True)) == 7
    verify_clean()


def test_done_with_a_shortfall_on_the_second_line_changes_nothing() -> None:
    plenty, scarce = stocked(10), stocked(2)
    project = planned((plenty, 4), (scarce, 5))
    reservations.reserve(project, plenty, 3)
    AuditEvent.objects.all().delete()

    with pytest.raises(ShortfallError) as raised:
        service.set_status(project, "done")

    assert raised.value.shortfalls == [(scarce, 3)]
    assert scarce.name in str(raised.value)
    assert Project.objects.get(pk=project.pk).status == "planned"
    first = line_of(project, plenty)
    assert (first.reserved, first.consumed) == (3, 0)
    assert counters(plenty) == (10, 3)
    assert counters(scarce) == (2, 0)
    assert remaining(plenty) == [10]
    assert not Consumption.objects.exists()
    assert not AuditEvent.objects.exists()
    verify_clean()


def test_a_shortfall_lists_every_short_part() -> None:
    first, second = stocked(1), stocked(2)
    project = planned((first, 4), (second, 3))

    with pytest.raises(ShortfallError) as raised:
        service.set_status(project, "done")

    assert sorted((p.pk, m) for p, m in raised.value.shortfalls) == sorted(
        [(first.pk, 3), (second.pk, 1)]
    )
    verify_clean()


def test_shortfall_counts_other_projects_holds_as_unavailable() -> None:
    part = stocked(10)
    holder, finisher = planned((part, 8), name="A"), planned((part, 5), name="B")
    reservations.reserve(holder)

    with pytest.raises(ShortfallError) as raised:
        service.set_status(finisher, "done")

    assert raised.value.shortfalls == [(part, 3)]
    assert counters(part) == (10, 8)
    verify_clean()


def test_allow_partial_skips_a_line_with_no_stock() -> None:
    empty, stocked_part = stocked(), stocked(5)
    project = planned((empty, 3), (stocked_part, 2))

    service.set_status(project, "done", allow_partial=True)

    assert (line_of(project, empty).reserved, line_of(project, empty).consumed) == (
        0,
        0,
    )
    assert line_of(project, stocked_part).consumed == 2
    assert Consumption.objects.filter(line=line_of(project, empty)).count() == 0
    assert Project.objects.get(pk=project.pk).status == "done"
    verify_clean()


def test_allow_partial_consumes_the_hold_plus_what_is_available() -> None:
    part = stocked(6)
    other = planned((part, 4), name="Other")
    project = planned((part, 9))
    reservations.reserve(other)
    reservations.reserve(project, part, 1)  # free is now 1, project holds 1

    service.set_status(project, "done", allow_partial=True)

    line = line_of(project, part)
    assert (line.reserved, line.consumed) == (0, 2)  # held 1 + available 1
    assert sum(Consumption.objects.values_list("quantity", flat=True)) == 2
    assert counters(part) == (4, 4)  # the other project's hold is untouched
    verify_clean()


def test_done_writes_one_event_covering_every_changed_row() -> None:
    part = stocked(5)
    project = planned((part, 3))
    reservations.reserve(project)
    AuditEvent.objects.all().delete()

    service.set_status(project, "done")

    (event,) = AuditEvent.objects.all()
    assert event.action == "project.complete"
    changes = {(c.model, c.op) for c in event.changes.all()}
    assert changes == {
        ("projects.Project", "update"),
        ("projects.ProjectLine", "update"),
        ("projects.Consumption", "create"),
        ("inventory.PartType", "update"),
        ("inventory.StockItem", "update"),
    }
    part_change = event.changes.get(model="inventory.PartType")
    assert part_change.before == {"on_hand": 5, "reserved": 3}
    assert part_change.after == {"on_hand": 2, "reserved": 0}


# cancelled


def test_cancel_releases_holds_and_restores_availability() -> None:
    part = stocked(10)
    project = planned((part, 6), status="active")
    reservations.reserve(project)
    other = planned((part, 8), name="Other")
    with pytest.raises(InsufficientStock):
        reservations.reserve(other, part, 8)

    service.set_status(project, "cancelled")

    assert counters(part) == (10, 0)
    assert line_of(project, part).reserved == 0
    assert Project.objects.get(pk=project.pk).status == "cancelled"
    assert remaining(part) == [10]  # no stock moved
    assert reservations.reserve(other, part, 8) == {part.pk: 8}
    verify_clean()


def test_cancel_records_one_event() -> None:
    part = stocked(10)
    project = planned((part, 6))
    reservations.reserve(project)
    AuditEvent.objects.all().delete()

    service.set_status(project, "cancelled")

    (event,) = AuditEvent.objects.all()
    assert event.action == "project.cancel"
    verify_clean()


@pytest.mark.parametrize(
    "call",
    [
        lambda p, part: service.set_status(p, "cancelled"),
        lambda p, part: service.set_status(p, "done"),
        lambda p, part: service.set_line(p, part, 2),
        lambda p, part: service.remove_line(p, part),
        lambda p, part: service.create_project("X", [(part, 1)]),
    ],
)
def test_read_only_actor_cannot_change_projects(call) -> None:
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)
    AuditEvent.objects.all().delete()
    before = Project.objects.count()

    with (
        use_actor(ActorContext(None, "viewer", 1, "ro", "mcp", True)),
        pytest.raises(PermissionDenied),
    ):
        call(project, part)

    assert Project.objects.count() == before
    assert Project.objects.get(pk=project.pk).status == "planned"
    assert counters(part) == (10, 4)
    assert not AuditEvent.objects.exists()
    verify_clean()


def test_set_line_cannot_go_below_what_is_already_consumed() -> None:
    part = stocked(10)
    project = planned((part, 6))
    reservations.reserve(project, part, 2)
    ProjectLine.objects.filter(project=project).update(consumed=3)  # as after an undo

    with pytest.raises(ProjectError, match="already consumed"):
        service.set_line(project, part, 2)

    line = line_of(project, part)
    assert (line.quantity, line.reserved, line.consumed) == (6, 2, 3)
    assert counters(part) == (10, 2)
    verify_clean()


def test_a_missing_part_is_a_project_error() -> None:
    gone = make_part()
    project = planned()
    gone.delete()

    with pytest.raises(ProjectError, match="does not exist"):
        service.set_line(project, gone, 1)
    with pytest.raises(ProjectError, match="does not exist"):
        service.create_project("Other", [(gone, 1)])

    assert Project.objects.count() == 1
    assert not ProjectLine.objects.exists()


# update_project


def test_update_project_changes_name_and_description_in_one_event() -> None:
    project = planned(name="Robot", description="old")
    AuditEvent.objects.all().delete()

    result = service.update_project(project, name="  Rover ", description="new")

    project.refresh_from_db()
    assert (result.name, project.name, project.description) == ("Rover", "Rover", "new")
    (event,) = AuditEvent.objects.all()
    assert event.action == "project.update"
    (change,) = event.changes.all()
    assert (change.before["name"], change.before["description"]) == ("Robot", "old")
    assert (change.after["name"], change.after["description"]) == ("Rover", "new")


def test_update_project_changes_one_field_and_leaves_the_other() -> None:
    project = planned(name="Robot", description="keep")

    service.update_project(project, name="Rover")

    project.refresh_from_db()
    assert (project.name, project.description) == ("Rover", "keep")


def test_update_project_without_changes_writes_nothing() -> None:
    project = planned(name="Robot", description="same")
    before = Project.objects.get(pk=project.pk)
    AuditEvent.objects.all().delete()

    service.update_project(project)
    service.update_project(project, name="Robot", description="same")

    after = Project.objects.get(pk=project.pk)
    assert (after.name, after.description, after.updated_at) == (
        before.name,
        before.description,
        before.updated_at,
    )
    assert not AuditEvent.objects.exists()


@pytest.mark.parametrize("name", ["  ", "x" * 201])
def test_update_project_validates(name) -> None:
    project = planned(name="Robot")

    with pytest.raises(ValidationError):
        service.update_project(project, name=name)

    assert Project.objects.get(pk=project.pk).name == "Robot"


def test_update_project_refuses_a_read_only_actor() -> None:
    project = planned(name="Robot")
    AuditEvent.objects.all().delete()

    with (
        use_actor(ActorContext(None, "viewer", 1, "ro", "mcp", True)),
        pytest.raises(PermissionDenied),
    ):
        service.update_project(project, name="Rover")

    assert Project.objects.get(pk=project.pk).name == "Robot"
    assert not AuditEvent.objects.exists()


def test_update_project_works_on_a_done_project() -> None:
    part = stocked(5)
    project = planned((part, 2))
    service.set_status(project, "done")

    service.update_project(project, description="shipped")

    done = Project.objects.get(pk=project.pk)
    assert (done.status, done.description) == ("done", "shipped")
    assert counters(part) == (3, 0)
    verify_clean()


def test_set_line_summary_uses_the_parts_display_unit() -> None:
    part = make_part(name="Wire", unit="m")
    project = planned()

    service.set_line(project, part, 500)
    service.set_line(project, part, 1500)

    event = AuditEvent.objects.filter(action="project.set_line").latest("pk")
    assert event.summary == "Set Wire in Robot to 1.5 m"


def test_set_line_with_the_same_quantity_writes_no_audit_event() -> None:
    part = make_part()
    project = planned((part, 3))

    service.set_line(project, part, 3)

    assert not AuditEvent.objects.filter(action="project.set_line").exists()
