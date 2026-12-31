"""Take-outs, returns and write-off: what stays out of stock changes, undo and resubmits."""

import pytest
from django.urls import reverse

from audit.models import AuditEvent
from audit.undo import UndoConflict, undo
from inventory.csvio import STOCK_COLUMNS, plan_import
from inventory.models import Checkout, StockItem
from inventory.services import catalog, stock, tools
from inventory.tests.factories import make_category, make_location, make_part
from projects.services import projects as project_service
from projects.tests.helpers import planned, stocked, verify_clean


def make_tool(name: str, quantity: int = 1, **kwargs):
    part = make_part(make_category(), name=name, is_tool=True, **kwargs)
    return stock.receive(part, make_location(f"{name} rack"), quantity)


def post(client, name: str, pk: int, data: dict, **kwargs):
    return client.post(reverse(f"inventory:{name}", args=[pk]), data, **kwargs)


def out() -> list[tuple[int, str, bool]]:
    return [
        (c.quantity, c.holder, c.returned_at is None)
        for c in Checkout.objects.order_by("pk")
    ]


@pytest.mark.django_db
def test_nothing_can_cut_a_row_below_what_is_out(client_logged_in):
    client = client_logged_in
    lot = make_tool("Clamps", 10)
    part = lot.part_type
    taken = post(
        client, "take_out", part.pk,
        {"item": lot.pk, "quantity": "3", "holder": "Sam", "seen": "0"},
    )  # fmt: skip
    assert taken.status_code == 302

    for name, data in (
        ("part_stock_adjust", {"adjust-item": lot.pk, "adjust-delta": "-8"}),
        ("part_stock_set", {"set-item": lot.pk, "set-quantity": "2"}),
    ):
        refused = post(client, name, part.pk, data)
        assert (refused.status_code, "3 of these are out" in refused.text) == (
            422,
            True,
        )
    shelf = make_location("Shelf")
    moved = post(
        client, "location_move_stock", shelf.pk, {"item": lot.pk, "quantity": "8"}
    )
    assert (moved.status_code, "3 of these are out" in moved.text) == (400, True)
    row = [part.category.name, part.name, lot.location.name, "2", "", lot.code]
    csv = f"{','.join(STOCK_COLUMNS[:6])}\n{','.join(row)}\n".encode()
    assert "3 of these are out" in plan_import(csv, "stock").errors[0].text
    with pytest.raises(catalog.CatalogError, match="taken out"):
        catalog.update_part_type(part, is_tool=False)

    stock.move(lot, shelf, 7)
    lot.refresh_from_db()
    assert lot.quantity == 3
    verify_clean()


@pytest.mark.django_db
def test_undo_cannot_leave_more_out_than_a_row_holds(user):
    lot = make_tool("Clamps", 2)
    part, place = lot.part_type, lot.location
    stock.receive(part, place, 5)
    received = AuditEvent.objects.latest("id")
    project = planned((stocked(1), 1), name="Bench")
    created = AuditEvent.objects.latest("id")
    tools.take_out(lot, 4, project=project)

    with pytest.raises(UndoConflict, match="4 would be out of a row that holds 2"):
        undo(received)
    # Deleting the project a take-out names is refused, not a crash.
    with pytest.raises(UndoConflict, match="later work depends on it"):
        undo(created)

    # A returned take-out stops the tool flag going, until then only undo could skip it.
    tools.return_tool(Checkout.objects.get())
    returned = AuditEvent.objects.latest("id")
    catalog.update_part_type(part, is_tool=False)
    with pytest.raises(UndoConflict, match="units are taken out"):
        undo(returned)
    lot.refresh_from_db()
    assert (lot.quantity, out()) == (7, [(4, "", False)])


@pytest.mark.django_db
def test_write_off_closes_the_take_out_and_one_undo_restores_both(client_logged_in):
    client = client_logged_in
    printer = make_tool("Printer", tracked_individually=True)
    part = printer.part_type
    stock.receive(part, make_location("Attic"), 1)
    project = planned((stocked(1), 1), name="Shed")
    page = reverse("inventory:part_detail", args=[part.pk])

    post(client, "set_condition", part.pk, {"item": printer.pk, "condition": "broken"})
    both = post(client, "take_out", part.pk, {"item": printer.pk, "seen": "0"})
    assert (both.status_code, "Give a project or a name" in both.text) == (422, True)
    taken = post(
        client, "take_out", part.pk,
        {"item": printer.pk, "project": project.pk, "seen": "0"},
        follow=True,
    )  # fmt: skip
    assert "Printer is broken." in taken.text
    assert "Shed" in client.get(page).text
    assert "1 of 2 pcs out" in client.get(reverse("inventory:tool_list")).text.replace(
        "\xa0", " "
    )
    on_project = client.get(reverse("projects:detail", args=[project.pk])).text
    assert "Tools still out" in on_project

    events = AuditEvent.objects.count()
    post(
        client, "write_off", part.pk,
        {"source": f"item:{printer.pk}", "reason": "dropped", "seen": "2"},
    )  # fmt: skip

    assert AuditEvent.objects.count() == events + 1
    printer.refresh_from_db()
    assert (printer.quantity, Checkout.objects.get().returned_at is None) == (0, False)

    undo(AuditEvent.objects.latest("id"))

    printer.refresh_from_db()
    assert (printer.quantity, Checkout.objects.get().returned_at) == (1, None)
    assert StockItem.objects.get(pk=printer.pk).condition == "broken"
    assert client.get(page).status_code == 200
    verify_clean()


@pytest.mark.django_db
def test_submitting_a_tool_form_twice_acts_once(client_logged_in):
    client = client_logged_in
    lot = make_tool("Clamps", 10)
    part = lot.part_type

    def twice(name: str, pk: int, data: dict, refusal: str) -> None:
        post(client, name, pk, data)
        again = post(client, name, pk, data, follow=True)
        assert refusal in again.text

    twice(
        "take_out", part.pk,
        {"item": lot.pk, "quantity": "5", "holder": "Sam", "seen": "0"},
        "already taken out since this page was opened",
    )  # fmt: skip
    checkout = Checkout.objects.get()
    twice(
        "return_tool", checkout.pk, {"quantity": "2", "seen": "5"},
        "already returned in part",
    )  # fmt: skip
    twice(
        "write_off", part.pk,
        {"source": f"out:{checkout.pk}", "quantity": "3", "reason": "lost", "seen": "10"},
        "changed since this page was opened",
    )  # fmt: skip

    lot.refresh_from_db()
    assert lot.quantity == 7
    assert out() == [(3, "Sam", False), (2, "Sam", False)]
    verify_clean()


@pytest.mark.django_db
def test_write_off_refuses_a_take_out_of_another_row(user):
    first = make_tool("Drill", tracked_individually=True)
    second = stock.receive(first.part_type, make_location("Attic"), 1)
    taken = tools.take_out(first, holder="Alex")

    with pytest.raises(stock.StockError, match="not open on this row"):
        tools.write_off(second, 1, "lost", checkout=taken)
    second.refresh_from_db()
    assert (second.quantity, out()) == (1, [(1, "Alex", True)])


@pytest.mark.django_db
def test_take_outs_from_two_places_are_told_apart(client_logged_in):
    lot = make_tool("Clamps", 2)
    other = stock.receive(lot.part_type, make_location("Attic"), 2)
    tools.take_out(lot, holder="Alex")
    tools.take_out(other, holder="Alex")

    page = client_logged_in.get(
        reverse("inventory:part_detail", args=[lot.part_type_id])
    ).text

    for place in ("Clamps rack", "Attic"):
        assert f"Alex ({place}): 1 pcs out" in page.replace("\xa0", " ")


@pytest.mark.django_db
@pytest.mark.parametrize("closed", ["done", "cancelled"])
def test_a_take_out_can_be_restored_after_its_project_closed(user, closed):
    lot = make_tool("Drill")
    project = planned((stocked(1), 1), name="Bench")
    tools.take_out(lot, project=project)
    undo(AuditEvent.objects.latest("id"))
    undone = AuditEvent.objects.latest("id")
    project_service.set_status(project, closed)

    undo(undone)

    assert out() == [(1, "", True)]
