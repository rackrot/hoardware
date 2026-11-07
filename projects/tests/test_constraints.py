import pytest
from django.db import IntegrityError, transaction

from inventory.tests.factories import make_part, make_stock
from inventory.units import MAX_QUANTITY
from projects.models import Consumption, Project, ProjectLine


def reject(fn):
    with pytest.raises(IntegrityError), transaction.atomic():
        fn()


@pytest.fixture
def project(db):
    return Project.objects.create(name="Robot")


@pytest.fixture
def line(project):
    return ProjectLine.objects.create(
        project=project, part_type=make_part(), quantity=10
    )


def test_project_defaults_to_planned(project):
    assert project.status == Project.Status.PLANNED


def test_project_status_must_be_in_the_set(db):
    for status in ("planned", "active", "done", "cancelled"):
        Project.objects.create(name=status, status=status)
    reject(lambda: Project.objects.create(name="x", status="paused"))
    reject(lambda: Project.objects.create(name="x", status=""))


def test_line_quantity_must_be_positive(project):
    reject(
        lambda: ProjectLine.objects.create(
            project=project, part_type=make_part(), quantity=0
        )
    )
    reject(
        lambda: ProjectLine.objects.create(
            project=project, part_type=make_part(), quantity=-1
        )
    )


def test_line_reserved_and_consumed_must_not_be_negative(line):
    reject(lambda: ProjectLine.objects.filter(pk=line.pk).update(reserved=-1))
    reject(lambda: ProjectLine.objects.filter(pk=line.pk).update(consumed=-1))


def test_line_reserved_must_not_exceed_quantity(line):
    ProjectLine.objects.filter(pk=line.pk).update(reserved=10)
    reject(lambda: ProjectLine.objects.filter(pk=line.pk).update(reserved=11))


def test_line_reserved_plus_consumed_must_not_exceed_quantity(line):
    ProjectLine.objects.filter(pk=line.pk).update(reserved=6, consumed=4)
    reject(lambda: ProjectLine.objects.filter(pk=line.pk).update(consumed=5))
    reject(lambda: ProjectLine.objects.filter(pk=line.pk).update(reserved=7))
    line.refresh_from_db()
    assert (line.reserved, line.consumed) == (6, 4)


def test_one_line_per_part_per_project(project, line):
    reject(
        lambda: ProjectLine.objects.create(
            project=project, part_type=line.part_type, quantity=1
        )
    )
    other = Project.objects.create(name="Other")
    ProjectLine.objects.create(project=other, part_type=line.part_type, quantity=1)


def test_consumption_quantity_must_be_positive(line):
    item = make_stock(line.part_type, quantity=5)
    Consumption.objects.create(line=line, stock_item=item, quantity=1)
    reject(lambda: Consumption.objects.create(line=line, stock_item=item, quantity=0))
    reject(lambda: Consumption.objects.create(line=line, stock_item=item, quantity=-1))


def test_line_quantity_above_max_rejected(project):
    ProjectLine.objects.create(
        project=project, part_type=make_part(), quantity=MAX_QUANTITY
    )
    reject(
        lambda: ProjectLine.objects.create(
            project=project, part_type=make_part(), quantity=MAX_QUANTITY + 1
        )
    )


def test_consumption_quantity_above_max_rejected(line):
    item = make_stock(line.part_type, quantity=5)
    Consumption.objects.create(line=line, stock_item=item, quantity=MAX_QUANTITY)
    reject(
        lambda: Consumption.objects.create(
            line=line, stock_item=item, quantity=MAX_QUANTITY + 1
        )
    )
