"""Kit contents: undo of an edit, a second submit, and the tool flag."""

import pytest
from django.urls import reverse

from audit.models import AuditEvent
from audit.undo import UndoConflict, undo
from inventory.models import KitItem
from inventory.services import catalog, stock, tools
from inventory.tests.factories import make_category, make_location, make_part


def make_kit():
    part = make_part(
        make_category(), name="Sockets", is_tool=True, tracked_individually=True
    )
    return stock.receive(part, make_location("Shelf"), 1)


def lines() -> list[tuple[str, int, int]]:
    return [(i.name, i.quantity, i.missing) for i in KitItem.objects.order_by("name")]


def form(item, seen: str, *rows: tuple) -> dict:
    """A posted edit of `item`'s list; the first `INITIAL` rows are the listed ones."""
    prefix = f"kit-{item.pk}"
    data = {
        "item": item.pk,
        "seen": seen,
        f"{prefix}-TOTAL_FORMS": len(rows),
        f"{prefix}-INITIAL_FORMS": item.kit_items.count(),
    }
    for n, (name, quantity, missing) in enumerate(rows):
        data[f"{prefix}-{n}-name"] = name
        data[f"{prefix}-{n}-quantity"] = quantity
        data[f"{prefix}-{n}-missing"] = missing
    return data


@pytest.mark.django_db
def test_undoing_an_edit_restores_the_dropped_item_with_its_missing_count(
    client_logged_in,
):
    kit = make_kit()
    part = kit.part_type
    stock.receive(part, make_location("Attic"), 1)  # two units, one page
    tools.set_kit(kit, [("8 mm", 1, 0), ("Hex bits", 12, 3)])
    url = reverse("inventory:set_kit", args=[part.pk])
    seen = tools.kit_version(kit.kit_items.all())
    edit = form(kit, seen, ("8 mm", "1", "1"), ("", "12", "3"))

    assert client_logged_in.post(url, edit).status_code == 302
    assert lines() == [("8 mm", 1, 1)]

    # The same page submitted again would overwrite what is there now.
    again = client_logged_in.post(url, edit)
    assert (again.status_code, "changed since" in again.text) == (422, True)

    undo(AuditEvent.objects.latest("id"))

    assert lines() == [("8 mm", 1, 0), ("Hex bits", 12, 3)]
    page = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk]))
    assert page.status_code == 200
    assert "3 missing" in client_logged_in.get(reverse("inventory:tool_list")).text


@pytest.mark.django_db
def test_a_part_with_a_contents_list_stays_a_tool_also_through_undo(user):
    kit = make_kit()
    part = kit.part_type
    tools.set_kit(kit, [("8 mm", 1, 0)])
    with pytest.raises(catalog.CatalogError, match="contents list"):
        catalog.update_part_type(part, is_tool=False)

    tools.set_kit(kit, [])
    cleared = AuditEvent.objects.latest("id")
    catalog.update_part_type(part, is_tool=False)

    with pytest.raises(UndoConflict, match="stays a tool"):
        undo(cleared)
    assert lines() == []
