"""Barrier-released threads against the file-backed SQLite test DB (PLAN 2.4, S7 step 6)."""

import pytest

from audit.models import AuditEvent
from inventory.models import StockItem
from inventory.services import stock
from inventory.services.stock import InsufficientStock, ReservedStock
from projects.models import Consumption, Project, ProjectLine
from projects.services import projects as service
from projects.services import reservations
from projects.services.projects import InvalidTransition, ProjectError
from projects.tests.helpers import (
    counters,
    planned,
    run_together,
    stocked,
    verify_clean,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_competing_exact_reservations_never_exceed_what_is_on_hand() -> None:
    part = stocked(10)
    projects = [planned((part, 8), name="A"), planned((part, 8), name="B")]
    verify_clean()

    results, errors = run_together(
        lambda i: reservations.reserve(projects[i % 2], part, 8)
    )

    # 8 of 10 for one project leaves 2: every other attempt is refused
    assert len(results) == 1
    assert all(isinstance(e, InsufficientStock | ProjectError) for e in errors), errors
    assert sorted(ProjectLine.objects.values_list("reserved", flat=True)) == [0, 8]
    assert counters(part) == (10, 8)
    verify_clean()


def test_competing_reserve_all_fills_but_never_overfills() -> None:
    part = stocked(10)
    projects = [planned((part, 8), name="A"), planned((part, 8), name="B")]
    verify_clean()

    results, errors = run_together(lambda i: reservations.reserve(projects[i % 2]))

    assert not errors, errors
    assert sum(sum(held.values()) for held in results) == 10
    reserved = sorted(ProjectLine.objects.values_list("reserved", flat=True))
    assert reserved == [2, 8]
    assert counters(part) == (10, 10)
    # only calls that changed something leave an audit event
    assert AuditEvent.objects.filter(action="project.reserve").count() == 2
    verify_clean()


def test_concurrent_done_consumes_exactly_once() -> None:
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project, part, 2)
    verify_clean()

    results, errors = run_together(lambda i: service.set_status(project, "done"))

    assert len(results) == 1
    assert all(isinstance(e, InvalidTransition) for e in errors), errors
    assert counters(part) == (6, 0)
    assert sum(Consumption.objects.values_list("quantity", flat=True)) == 4
    assert AuditEvent.objects.filter(action="project.complete").count() == 1
    verify_clean()


def test_done_racing_stock_removal_never_leaves_reserved_above_on_hand() -> None:
    part = stocked(10)
    project = planned((part, 5))
    reservations.reserve(project)
    lot = StockItem.objects.get(part_type=part)
    verify_clean()

    def work(i: int):
        if i % 2:
            return "adjust", stock.adjust(lot, -3)
        return "done", service.set_status(project, "done")

    results, errors = run_together(work)

    assert all(
        isinstance(e, InvalidTransition | ReservedStock | InsufficientStock)
        for e in errors
    ), errors
    done = [r for kind, r in results if kind == "done"]
    adjusted = [r for kind, r in results if kind == "adjust"]
    assert len(done) == 1
    assert Project.objects.get(pk=project.pk).status == "done"
    on_hand, reserved = counters(part)
    assert reserved == 0
    assert on_hand == 10 - 5 - 3 * len(adjusted)  # every success is accounted for
    assert on_hand >= 0
    lot.refresh_from_db()
    assert lot.quantity == on_hand
    verify_clean()
