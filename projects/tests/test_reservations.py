import random

import pytest
from django.core.exceptions import PermissionDenied

from audit.context import ActorContext, use_actor
from audit.models import AuditEvent
from inventory.models import StockItem
from inventory.services import stock
from inventory.services.stock import InsufficientStock, StockError
from projects.models import ProjectLine
from projects.services import projects as project_service
from projects.services import reservations
from projects.services.projects import ProjectError, ShortfallError
from projects.tests.helpers import counters, planned, stocked, verify_clean

pytestmark = pytest.mark.django_db


def line_of(project, part) -> ProjectLine:
    return ProjectLine.objects.get(project=project, part_type=part)


def test_reserve_all_holds_what_is_needed_or_available_whichever_is_less() -> None:
    plenty, scarce = stocked(10), stocked(3)
    project = planned((plenty, 4), (scarce, 5))

    held = reservations.reserve(project)

    assert held == {plenty.pk: 4, scarce.pk: 3}
    assert line_of(project, plenty).reserved == 4
    assert line_of(project, scarce).reserved == 3
    assert counters(plenty) == (10, 4)
    assert counters(scarce) == (3, 3)
    verify_clean()


def test_reserve_again_only_tops_up_what_is_still_needed() -> None:
    part = stocked(10)
    project = planned((part, 6))
    reservations.reserve(project, part, 2)

    held = reservations.reserve(project)

    assert held == {part.pk: 4}
    assert counters(part) == (10, 6)
    assert reservations.reserve(project) == {}
    verify_clean()


def test_reserve_exact_amount_beyond_available_is_refused_and_writes_nothing() -> None:
    part = stocked(5)
    project = planned((part, 8))
    AuditEvent.objects.all().delete()

    with pytest.raises(InsufficientStock):
        reservations.reserve(project, part, 6)

    assert line_of(project, part).reserved == 0
    assert counters(part) == (5, 0)
    assert not AuditEvent.objects.exists()
    verify_clean()


def test_reserve_more_than_the_line_needs_is_refused() -> None:
    part = stocked(10)
    project = planned((part, 4))

    with pytest.raises(ProjectError):
        reservations.reserve(project, part, 5)

    assert counters(part) == (10, 0)


def test_reserve_part_without_quantity_holds_as_much_as_possible_for_that_line() -> (
    None
):
    first, second = stocked(2), stocked(9)
    project = planned((first, 5), (second, 5))

    assert reservations.reserve(project, first) == {first.pk: 2}

    assert counters(second) == (9, 0)


@pytest.mark.parametrize(
    "call",
    [
        lambda p, part: reservations.reserve(p, None, 1),
        lambda p, part: reservations.reserve(p, part, 0),
        lambda p, part: reservations.reserve(p, part, True),
        lambda p, part: reservations.release(p, part, -1),
        lambda p, part: reservations.release(p, None, 1),
        lambda p, part: reservations.reserve(p, stocked(1)),
    ],
)
def test_bad_arguments_are_refused(call) -> None:
    part = stocked(10)
    project = planned((part, 4))

    with pytest.raises(ProjectError):
        call(project, part)

    assert counters(part) == (10, 0)


def test_two_projects_cannot_reserve_more_than_exists() -> None:
    part = stocked(10)
    first = planned((part, 8), name="First")
    second = planned((part, 8), name="Second")

    reservations.reserve(first, part, 8)
    with pytest.raises(InsufficientStock):
        reservations.reserve(second, part, 3)
    assert reservations.reserve(second) == {part.pk: 2}

    assert counters(part) == (10, 10)
    assert line_of(first, part).reserved + line_of(second, part).reserved == 10
    verify_clean()


def test_release_frees_stock_for_another_project() -> None:
    part = stocked(10)
    first = planned((part, 8), name="First")
    second = planned((part, 8), name="Second")
    reservations.reserve(first)
    with pytest.raises(InsufficientStock):
        reservations.reserve(second, part, 8)

    released = reservations.release(first, part, 5)
    reservations.reserve(second, part, 7)

    assert released == {part.pk: 5}
    assert line_of(first, part).reserved == 3
    assert line_of(second, part).reserved == 7
    assert counters(part) == (10, 10)
    verify_clean()


def test_release_without_arguments_gives_back_every_hold() -> None:
    first, second = stocked(10), stocked(10)
    project = planned((first, 4), (second, 6))
    reservations.reserve(project)

    released = reservations.release(project)

    assert released == {first.pk: 4, second.pk: 6}
    assert counters(first) == (10, 0)
    assert counters(second) == (10, 0)
    verify_clean()


def test_release_more_than_held_is_refused() -> None:
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)

    with pytest.raises(ProjectError):
        reservations.release(project, part, 5)

    assert counters(part) == (10, 4)


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_terminal_projects_refuse_reserve_and_release(status) -> None:
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)
    project_service.set_status(project, status)

    for call in (reservations.reserve, reservations.release):
        with pytest.raises(ProjectError):
            call(project)

    assert counters(part)[1] == 0
    verify_clean()


def test_reserve_records_one_event_with_the_line_and_part_changes() -> None:
    part = stocked(10)
    project = planned((part, 4))
    AuditEvent.objects.all().delete()

    reservations.reserve(project)

    (event,) = AuditEvent.objects.all()
    assert event.action == "project.reserve"
    changes = {c.model: c for c in event.changes.all()}
    assert set(changes) == {"projects.ProjectLine", "inventory.PartType"}
    assert changes["projects.ProjectLine"].after == {"reserved": 4}
    assert changes["inventory.PartType"].before == {"reserved": 0}
    assert changes["inventory.PartType"].after == {"reserved": 4}


@pytest.mark.parametrize("call", [reservations.reserve, reservations.release])
def test_read_only_actor_cannot_reserve_or_release(call) -> None:
    part = stocked(10)
    project = planned((part, 4))
    AuditEvent.objects.all().delete()

    with (
        use_actor(ActorContext(None, "viewer", 1, "ro", "mcp", True)),
        pytest.raises(PermissionDenied),
    ):
        call(project)

    assert counters(part) == (10, 0)
    assert not AuditEvent.objects.exists()


def test_random_operations_never_break_the_counters() -> None:
    rng = random.Random(7)  # noqa: S311 (seeded, not security)
    parts = [stocked(6, 4), stocked(9), stocked(5, 5, tracked_individually=True)]
    projects = [
        planned(*[(p, rng.randint(3, 12)) for p in parts], name=f"P{i}")
        for i in range(3)
    ]
    refused = (InsufficientStock, ProjectError, ShortfallError, StockError)

    def one_step() -> None:
        project = rng.choice(projects)
        part = rng.choice(parts)
        match rng.choice(
            ["reserve", "reserve_all", "release", "set_line", "adjust", "done"]
        ):
            case "reserve":
                reservations.reserve(project, part, rng.randint(1, 6))
            case "reserve_all":
                reservations.reserve(project)
            case "release":
                reservations.release(project, part, rng.randint(1, 6))
            case "set_line":
                project_service.set_line(project, part, rng.randint(1, 12))
            case "adjust":
                item = rng.choice(list(StockItem.objects.filter(part_type=part)))
                stock.adjust(item, rng.randint(-4, 4) or 1)
            case "done" if rng.random() < 0.15:
                project_service.set_status(project, "done", allow_partial=True)

    succeeded = 0
    for _ in range(150):
        try:
            one_step()
            succeeded += 1
        except refused:
            pass
        verify_clean()

    assert succeeded > 50  # the run exercises real changes, not just refusals
    assert AuditEvent.objects.filter(action="project.reserve").exists()
