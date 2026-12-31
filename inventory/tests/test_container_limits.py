import pytest
from django.test import Client
from django.urls import reverse

from audit.models import AuditEvent
from audit.undo import UndoConflict, undo
from inventory import csvio
from inventory.models import PartType
from inventory.services import catalog, stock
from inventory.services.stock import StockError
from inventory.tests.factories import make_location, make_part

pytestmark = pytest.mark.django_db


def bottled(**kwargs) -> PartType:
    kwargs = {"unit": "ml", "container_size": 500_000_000} | kwargs
    return make_part(tracked_individually=True, container="bottle", **kwargs)


def test_a_stock_export_taken_before_a_unit_change_imports_as_a_no_op() -> None:
    part = bottled(container_size=500_000_100)  # 500.0001 mL
    stock.receive(part, make_location(), 500_000_100)
    rows = [",".join(row) for row in csvio.export_stock()]
    catalog.update_part_type(part, unit="l")

    plan = csvio.plan_import("\r\n".join(rows).encode(), "stock")

    assert [row.status for row in plan.rows] == ["unchanged"]


def test_container_sizing_is_refused_while_a_row_is_above_full() -> None:
    part = make_part(unit="ml", tracked_individually=True)
    item = stock.receive(part, make_location(), 5, initial_quantity=10)
    stock.set_quantity(item, 11)
    with pytest.raises(catalog.CatalogError):
        catalog.update_part_type(part, container_size=10)

    sized = bottled(container_size=10)
    row = stock.receive(sized, make_location(), 10)
    catalog.update_part_type(sized, container_size=None)
    cleared = AuditEvent.objects.latest("id")
    stock.set_quantity(row, 11)
    with pytest.raises(UndoConflict):
        undo(cleared)


def test_a_container_cannot_be_received_above_its_stated_full_amount() -> None:
    with pytest.raises(StockError):
        stock.receive(bottled(), make_location(), 11, initial_quantity=10)


def test_an_emptied_bottle_can_be_recounted(client_logged_in: Client) -> None:
    part = bottled()
    first = stock.receive(part, make_location(), 100)
    stock.receive(part, make_location(), 100)
    stock.set_quantity(first, 0)

    page = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk]))

    for key in ("adjust_form", "set_form"):
        choices = page.context[key].fields["item"].widget.choices
        assert first.pk in [pk for pk, _ in choices]


def test_confirmation_shows_a_size_added_with_a_unit_change(
    client_logged_in: Client,
) -> None:
    part = make_part(unit="ml")
    url = reverse("inventory:part_edit", args=[part.pk])
    form = {"name": part.name, "unit": "l", "container": "bottle"}

    shown = client_logged_in.post(url, form | {"container_size": "0.75"})

    rows = [tuple(c.replace("\xa0", " ") for c in r) for r in shown.context["rows"]]
    assert ("Full bottle", "none", "0.75 L") in rows
