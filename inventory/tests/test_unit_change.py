import re

import pytest
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.urls import reverse

from accounts import tokens
from audit.context import ActorContext, use_actor
from audit.models import AuditEvent
from audit.undo import UndoConflict, undo
from inventory import csvio
from inventory.models import PartType, StockItem, TaskSupply
from inventory.services import catalog, stock, tools
from inventory.tests.factories import make_location, make_part
from inventory.units import parse_quantity
from mcp_endpoint.tools import write
from projects.models import Consumption, Project, ProjectLine
from projects.services import projects, reservations
from shopping.models import ShoppingTick

pytestmark = pytest.mark.django_db

FT = 1_000_000  # one foot in base units; one metre is 1000


def last_event() -> AuditEvent:
    return AuditEvent.objects.latest("id")


def test_fully_reserved_stock_converts_with_every_stored_amount() -> None:
    part = make_part(unit="ft", min_stock=5 * FT, price_micros=600_000)
    for _ in range(2):
        stock.receive(part, make_location(), 1_000_100)
    done = projects.create_project("Done", [(part, 500_100)])
    projects.set_status(done, Project.Status.ACTIVE)
    projects.set_status(done, Project.Status.DONE)
    held = projects.create_project("Drain", [(part, 1_500_100)])
    reservations.reserve(held)
    printer = stock.receive(
        make_part(is_tool=True, tracked_individually=True), make_location(), 1
    )
    tools.save_job(printer, name="Lube", supplies=[(part, FT // 2)])
    ShoppingTick.objects.create(part=part, amount=FT)
    part.refresh_from_db()
    assert part.on_hand == part.reserved == 1_500_100

    part = catalog.update_part_type(part, unit="m")

    call_command("verify_stock")
    rows = list(
        StockItem.objects.filter(part_type=part).values_list("quantity", flat=True)
    )
    line = ProjectLine.objects.get(project=held)
    # Supply rounds up, claims round down, and the line still needs what is unheld.
    assert (part.on_hand, part.reserved) == (sum(rows), 457)
    assert (line.quantity, line.reserved, line.consumed) == (457, 457, 0)
    assert Consumption.objects.get().quantity == 153
    assert ProjectLine.objects.get(project=done).consumed == 152
    assert TaskSupply.objects.get().quantity == 153
    assert (part.min_stock, part.price_micros) == (1524, 1_968_504)
    assert not ShoppingTick.objects.exists()


def test_nothing_older_than_a_unit_change_can_be_undone() -> None:
    part = make_part(unit="ft")
    item = stock.receive(part, make_location(), 10 * FT)
    stock.adjust(item, -FT)
    adjusted = last_event()
    project = projects.create_project("Drain", [(part, FT)])
    projects.remove_line(project, part)
    removed = last_event()
    catalog.update_part_type(part, unit="m")
    changed = last_event()

    for event, why in (
        (adjusted, "unit changed after"),
        (removed, "unit changed after"),
        (changed, "change the unit back"),
    ):
        with pytest.raises(UndoConflict, match=why):
            undo(event)

    assert StockItem.objects.get().quantity == 2744  # 9 ft
    assert not ProjectLine.objects.exists()

    other = stock.receive(make_part(unit="ft"), make_location(), 2 * FT)
    stock.adjust(other, -FT)
    undo(last_event())  # another part's unit change is no reason to refuse
    other.refresh_from_db()
    assert other.quantity == 2 * FT


def edit_form(part: PartType, **changes) -> dict:
    """The edit page as a browser posts it for a `ft` part with 5 ft minimum."""
    return {
        "name": part.name,
        "unit": "m",
        "min_stock": "5",
        "min_stock_unit": "ft",
        "price": "0.6",
    } | changes


def confirmation(response) -> dict:
    """The hidden fields the confirmation page adds to the edit form's."""
    html = response.content.decode()
    return dict(re.findall(r'name="(seen|confirm)" value="([^"]+)"', html))


def stored(part: PartType) -> tuple:
    part.refresh_from_db()
    return part.unit, part.min_stock, part.price_micros, part.on_hand


def test_a_container_part_converts_its_size_with_its_rows(
    client_logged_in: Client,
) -> None:
    part = make_part(
        unit="fl_oz",
        tracked_individually=True,
        container="bottle",
        container_size=24 * FT,  # also one fl oz in base units
    )
    for quantity in (24 * FT, 7 * FT):
        stock.receive(part, make_location(), quantity)
    url = reverse("inventory:part_edit", args=[part.pk])
    form = {"name": part.name, "unit": "ml", "container": "bottle"}
    form |= {"container_size": "24", "container_size_unit": "fl_oz"}  # the prefill

    shown = client_logged_in.post(url, form)
    text = shown.content.decode().replace("\xa0", " ")
    assert re.search(r"Full bottle.*?24 fl oz.*?709\.76471 mL", text, re.S)
    client_logged_in.post(url, form | confirmation(shown))

    part.refresh_from_db()
    full = 709_764_710
    assert (part.unit, part.container_size) == ("ml", full)
    rows = StockItem.objects.values_list("quantity", "initial_quantity")
    assert sorted(rows) == [(207_014_707, full), (full, full)]
    call_command("verify_stock")


def test_web_change_waits_for_confirmation_and_converts_the_prefill_once(
    client_logged_in: Client,
) -> None:
    part = make_part(unit="ft", min_stock=5 * FT, price_micros=600_000)
    stock.receive(part, make_location(), 10 * FT)
    url = reverse("inventory:part_edit", args=[part.pk])

    shown = client_logged_in.post(url, edit_form(part))
    assert "1.524 m" in shown.content.decode().replace("\xa0", " ")
    assert stored(part) == ("ft", 5 * FT, 600_000, 10 * FT)

    client_logged_in.post(url, edit_form(part, **confirmation(shown)))
    assert stored(part) == ("m", 1524, 1_968_504, 3048)


def test_confirmation_converts_only_what_it_showed_and_only_once(
    client_logged_in: Client,
) -> None:
    part = make_part(unit="ft", min_stock=5 * FT, price_micros=600_000)
    item = stock.receive(part, make_location(), 10 * FT)
    url = reverse("inventory:part_edit", args=[part.pk])
    shown = client_logged_in.post(url, edit_form(part))
    stock.adjust(item, -FT)

    again = client_logged_in.post(url, edit_form(part, **confirmation(shown)))
    assert stored(part) == ("ft", 5 * FT, 600_000, 9 * FT)

    confirmed = edit_form(part, **confirmation(again))
    client_logged_in.post(url, confirmed)
    assert client_logged_in.post(url, confirmed).status_code == 302
    assert stored(part) == ("m", 1524, 1_968_504, 2744)


def test_replayed_confirmation_does_nothing_after_converting_back(
    client_logged_in: Client,
) -> None:
    part = make_part(unit="m", min_stock=3048)
    stock.receive(part, make_location(), 3048)
    url = reverse("inventory:part_edit", args=[part.pk])
    form = {
        "name": part.name,
        "unit": "ft",
        "min_stock": "3.048",
        "min_stock_unit": "m",
    }
    first = form | confirmation(client_logged_in.post(url, form))
    client_logged_in.post(url, first)
    part = catalog.update_part_type(PartType.objects.get(pk=part.pk), unit="m")
    catalog.update_part_type(part, notes="saved since")

    client_logged_in.post(url, first)

    part.refresh_from_db()
    assert (part.unit, part.notes, part.on_hand) == ("m", "saved since", 3048)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("channel", ["web", "mcp"])
def test_typed_amounts_are_parsed_under_the_write_lock(
    channel, client_logged_in: Client, user, monkeypatch
) -> None:
    """Otherwise a unit change can land between reading the unit and writing."""
    part = make_part(unit="ft")
    item = stock.receive(part, make_location(), FT)
    locked = []

    def parse(*args, **kwargs):
        locked.append(connection.in_atomic_block)
        return parse_quantity(*args, **kwargs)

    if channel == "web":
        monkeypatch.setattr("inventory.forms_catalog.parse_quantity", parse)
        url = reverse("inventory:part_stock_adjust", args=[part.pk])
        client_logged_in.post(url, {"adjust-item": item.pk, "adjust-delta": "1"})
    else:
        monkeypatch.setattr("mcp_endpoint.tools.common.parse_quantity", parse)
        token, _ = tokens.create_token(user, "t")
        actor = ActorContext(user.pk, user.username, token.pk, "t", "mcp", False)
        with use_actor(actor):
            write.adjust_stock(part.pk, delta="1")

    assert locked == [True]
    assert StockItem.objects.get().quantity == 2 * FT


def test_cross_kind_change_drops_the_shopping_tick() -> None:
    part = make_part(unit="m")
    ShoppingTick.objects.create(part=part, amount=1000)

    catalog.update_part_type(part, unit="count")

    assert not ShoppingTick.objects.exists()


def test_import_applies_a_stated_amount_that_keeps_its_integer() -> None:
    part = make_part(unit="m", name="Wire", min_stock=1000, price_micros=5)
    data = (
        "category,name,unit,min_stock\r\n"
        f"{part.category.name},Wire,mm,0.001\r\n"  # 1000 base units, as before
    ).encode()

    plan = csvio.plan_import(data, "parts")
    csvio.apply_import(data, "parts", expected_sha256=plan.sha256)

    part.refresh_from_db()
    assert (part.unit, part.min_stock, part.price_micros) == ("mm", 1000, 5)
