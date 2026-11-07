"""Builders and checks shared by the projects tests. Everything goes through the services,
so fixtures keep the cached counters consistent."""

import threading
from collections.abc import Callable
from io import StringIO

from django.core.management import call_command
from django.db import connection

from inventory.models import PartType
from inventory.services import stock
from inventory.tests.factories import make_location, make_part
from projects.models import Project
from projects.services import projects as project_service

THREADS = 8


def verify_clean() -> None:
    """`verify_stock` exits non-zero (CommandError) on any counter drift."""
    call_command("verify_stock", stdout=StringIO())


def stocked(*lots: int, **part_kwargs) -> PartType:
    """A part with one lot per quantity, each in its own location. A tracked part gets one
    instance per quantity instead."""
    part = make_part(**part_kwargs)
    for quantity in lots:
        stock.receive(part, make_location(), quantity)
    part.refresh_from_db()
    return part


def planned(*lines: tuple[PartType, int], name: str = "Robot", **kwargs) -> Project:
    return project_service.create_project(name, list(lines), **kwargs)


def counters(part: PartType) -> tuple[int, int]:
    part.refresh_from_db()
    return part.on_hand, part.reserved


def run_together(work: Callable[[int], object]) -> tuple[list, list[Exception]]:
    """Call `work(i)` in THREADS threads released at the same instant; return
    `(results, errors)`."""
    barrier = threading.Barrier(THREADS, timeout=30)
    results: list = []
    errors: list[Exception] = []

    def target(i: int) -> None:
        try:
            barrier.wait()
            results.append(work(i))
        except Exception as exc:  # noqa: BLE001 (collected and asserted on by the test)
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=target, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    return results, errors
