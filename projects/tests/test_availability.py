import pytest

from audit.models import AuditEvent
from projects.services import availability, reservations
from projects.services import projects as service
from projects.tests.helpers import counters, planned, stocked

pytestmark = pytest.mark.django_db


def statuses(project) -> dict:
    return {s.part.pk: s for s in availability.check(project)}


def test_enough_free_stock_means_no_shortfall() -> None:
    part = stocked(10)
    project = planned((part, 6))

    status = statuses(project)[part.pk]

    assert (status.needed, status.held, status.available, status.shortfall) == (
        6,
        0,
        10,
        0,
    )


def test_shortfall_is_what_neither_the_hold_nor_free_stock_covers() -> None:
    part = stocked(4)
    project = planned((part, 9))

    assert statuses(project)[part.pk].shortfall == 5


def test_own_hold_counts_once_and_other_holds_do_not_count() -> None:
    part = stocked(10)
    mine, other = planned((part, 8), name="Mine"), planned((part, 9), name="Other")
    reservations.reserve(mine, part, 5)  # free is 5
    mine_status = statuses(mine)[part.pk]
    assert (mine_status.held, mine_status.available, mine_status.shortfall) == (5, 5, 0)

    reservations.reserve(other, part, 5)  # free is 0

    mine_status = statuses(mine)[part.pk]
    assert (mine_status.held, mine_status.available) == (5, 0)
    assert mine_status.shortfall == 3  # needs 8, holds 5, nothing free
    other_status = statuses(other)[part.pk]
    assert other_status.shortfall == 4  # needs 9, holds 5, nothing free


def test_each_line_is_reported_with_its_own_part() -> None:
    first, second = stocked(2), stocked(20)
    project = planned((first, 5), (second, 5))

    result = statuses(project)

    assert (result[first.pk].shortfall, result[second.pk].shortfall) == (3, 0)


def test_consumed_quantity_is_no_longer_needed() -> None:
    part = stocked(3)
    project = planned((part, 6))
    service.set_status(project, "done", allow_partial=True)

    status = statuses(project)[part.pk]

    assert (status.needed, status.held, status.shortfall) == (3, 0, 3)


def test_check_changes_nothing_and_records_nothing() -> None:
    part = stocked(4)
    project = planned((part, 9))
    reservations.reserve(project)
    AuditEvent.objects.all().delete()

    availability.check(project)

    assert counters(part) == (4, 4)
    assert not AuditEvent.objects.exists()
