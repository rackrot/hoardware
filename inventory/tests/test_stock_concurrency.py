"""Barrier-released threads against the file-backed SQLite test DB (PLAN 2.4, S6 step 8)."""

import threading
from collections.abc import Callable
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection

from audit.models import AuditEvent
from inventory.models import PartType, StockItem
from inventory.services import stock
from inventory.services.stock import ReservedStock
from inventory.tests.factories import make_location, make_part, make_stock
from projects.models import Project, ProjectLine

pytestmark = pytest.mark.django_db(transaction=True)

THREADS = 8


def verify_clean() -> None:
    call_command("verify_stock", stdout=StringIO())  # raises CommandError on drift


def run_together(work: Callable[[], object]) -> tuple[list, list[Exception]]:
    """Call `work` in THREADS threads released at the same instant; return (results, errors)."""
    barrier = threading.Barrier(THREADS, timeout=30)
    results: list = []
    errors: list[Exception] = []

    def target() -> None:
        try:
            barrier.wait()
            results.append(work())
        except Exception as exc:  # noqa: BLE001 (collected and asserted on by the test)
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=target) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    return results, errors


def test_concurrent_removals_cannot_eat_reserved_stock() -> None:
    part, location = make_part(), make_location()
    lot = make_stock(part, location, quantity=10)
    project = Project.objects.create(name="Robot", status="planned")
    ProjectLine.objects.create(project=project, part_type=part, quantity=5, reserved=5)
    PartType.objects.filter(pk=part.pk).update(on_hand=10, reserved=5)
    verify_clean()

    results, errors = run_together(lambda: stock.adjust(lot, -3))

    assert len(results) == 1
    assert len(errors) == THREADS - 1
    assert all(isinstance(e, ReservedStock) for e in errors), errors
    lot.refresh_from_db()
    part.refresh_from_db()
    assert (lot.quantity, part.on_hand, part.reserved) == (7, 7, 5)
    assert AuditEvent.objects.filter(action="stock.adjust").count() == 1
    verify_clean()


def test_concurrent_receives_into_one_lot_lose_no_updates() -> None:
    part, location = make_part(), make_location()
    verify_clean()

    results, errors = run_together(lambda: stock.receive(part, location, 1))

    assert not errors, errors
    assert len(results) == THREADS
    (lot,) = StockItem.objects.filter(part_type=part)
    part.refresh_from_db()
    assert (lot.quantity, part.on_hand) == (THREADS, THREADS)
    assert AuditEvent.objects.filter(action="stock.receive").count() == THREADS
    verify_clean()
