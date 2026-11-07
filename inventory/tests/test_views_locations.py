import pytest
from django.urls import reverse

from inventory.models import Location, PartType, StockItem
from inventory.services import locations as location_service
from inventory.services import stock
from inventory.tests.factories import make_part

pytestmark = pytest.mark.django_db


def url(name: str, *args: int) -> str:
    return reverse(f"inventory:{name}", args=args)


def tid(response, testid: str) -> bool:
    return f'data-testid="{testid}"' in response.content.decode()


def test_anonymous_is_redirected_to_login(client) -> None:
    loc = location_service.create_location("Shop")
    for target in (url("location_tree"), url("location_detail", loc.pk)):
        response = client.get(target)
        assert response.status_code == 302
        assert "/accounts/login/" in response["Location"]
    response = client.post(url("location_delete", loc.pk))
    assert response.status_code == 302
    assert Location.objects.filter(pk=loc.pk).exists()


def test_create_nested_locations_and_tree_lists_them(client_logged_in) -> None:
    response = client_logged_in.post(url("location_create"), {"name": "Shop"})
    assert response.status_code == 302
    shop = Location.objects.get(name="Shop")
    client_logged_in.post(url("location_create"), {"name": "Shelf", "parent": shop.pk})
    shelf = Location.objects.get(name="Shelf")
    assert shelf.parent == shop
    page = client_logged_in.get(url("location_tree"))
    # the migration seeds an "Unsorted" root, so the tree holds three nodes
    assert page.content.decode().count('data-testid="location-node"') == 3


def test_duplicate_sibling_name_is_a_form_error(client_logged_in) -> None:
    location_service.create_location("Shop")
    count = Location.objects.count()
    response = client_logged_in.post(url("location_create"), {"name": "Shop"})
    assert response.status_code == 400
    assert tid(response, "create-errors")
    assert Location.objects.count() == count


def test_rename_persists_and_blank_is_rejected(client_logged_in) -> None:
    loc = location_service.create_location("Shop")
    client_logged_in.post(url("location_rename", loc.pk), {"name": "Workshop"})
    loc.refresh_from_db()
    assert loc.name == "Workshop"
    response = client_logged_in.post(url("location_rename", loc.pk), {"name": " "})
    assert response.status_code == 400
    loc.refresh_from_db()
    assert loc.name == "Workshop"


def test_move_into_own_child_shows_error_and_changes_nothing(client_logged_in) -> None:
    root = location_service.create_location("Shop")
    child = location_service.create_location("Shelf", root)
    before = list(Location.objects.values_list("pk", "parent_id", "path"))
    response = client_logged_in.post(
        url("location_move", root.pk), {"parent": child.pk}
    )
    assert response.status_code == 400
    assert tid(response, "move-errors")
    assert list(Location.objects.values_list("pk", "parent_id", "path")) == before


def test_move_location_rewrites_subtree(client_logged_in) -> None:
    a = location_service.create_location("A")
    b = location_service.create_location("B")
    leaf = location_service.create_location("Leaf", a)
    response = client_logged_in.post(url("location_move", a.pk), {"parent": b.pk})
    assert response.status_code == 302
    a.refresh_from_db()
    leaf.refresh_from_db()
    assert a.parent == b
    assert leaf.path == f"{a.path}{leaf.pk}/"
    assert leaf.path.startswith(b.path)


def test_delete_with_stock_is_refused(client_logged_in) -> None:
    loc = location_service.create_location("Bin")
    stock.receive(make_part(), loc, 5)
    response = client_logged_in.post(url("location_delete", loc.pk))
    assert response.status_code == 400
    assert tid(response, "delete-errors")
    assert Location.objects.filter(pk=loc.pk).exists()
    assert StockItem.objects.filter(location=loc).exists()


def test_delete_with_children_is_refused_and_empty_leaf_is_deleted(
    client_logged_in,
) -> None:
    root = location_service.create_location("Shop")
    leaf = location_service.create_location("Bin", root)
    response = client_logged_in.post(url("location_delete", root.pk))
    assert response.status_code == 400
    assert Location.objects.filter(pk__in=[root.pk, leaf.pk]).count() == 2
    response = client_logged_in.post(url("location_delete", leaf.pk))
    assert response.status_code == 302
    assert not Location.objects.filter(pk=leaf.pk).exists()


def test_split_part_shows_separate_rows_and_tree_counts(client_logged_in) -> None:
    part = make_part(name="M3 screw")
    shelf = location_service.create_location("Shelf")
    bin_a = location_service.create_location("A", shelf)
    bin_b = location_service.create_location("B", shelf)
    stock.receive(part, bin_a, 30)
    stock.receive(part, bin_b, 12)
    a_page = client_logged_in.get(url("location_detail", bin_a.pk)).content.decode()
    b_page = client_logged_in.get(url("location_detail", bin_b.pk)).content.decode()
    assert a_page.count('data-testid="stock-row"') == 1
    assert "30 count" in a_page
    assert "12 count" in b_page
    part.refresh_from_db()
    assert part.on_hand == 42
    tree = client_logged_in.get(url("location_tree")).content.decode()
    assert "1 part type, 2 stock rows" in tree  # Shelf subtree: one part, two rows


def test_move_stock_here_moves_part_of_a_lot(client_logged_in) -> None:
    part = make_part()
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    item = stock.receive(part, src, 10)
    response = client_logged_in.post(
        url("location_move_stock", dst.pk), {"item": item.pk, "quantity": "4"}
    )
    assert response.status_code == 302
    assert StockItem.objects.get(location=dst).quantity == 4
    item.refresh_from_db()
    assert item.quantity == 6
    part.refresh_from_db()
    assert part.on_hand == 10


def test_move_stock_over_quantity_is_inline_error_and_unchanged(
    client_logged_in,
) -> None:
    part = make_part()
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    item = stock.receive(part, src, 3)
    response = client_logged_in.post(
        url("location_move_stock", dst.pk),
        {"item": item.pk, "quantity": "9"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200  # htmx swaps only 2xx
    assert tid(response, "move-stock-errors")
    assert "<html" not in response.content.decode()
    item.refresh_from_db()
    assert item.quantity == 3
    assert not StockItem.objects.filter(location=dst).exists()


def test_move_stock_bad_quantity_text_is_a_form_error(client_logged_in) -> None:
    part = make_part(unit=PartType.Unit.COUNT)
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    item = stock.receive(part, src, 3)
    response = client_logged_in.post(
        url("location_move_stock", dst.pk), {"item": item.pk, "quantity": "1.5"}
    )
    assert response.status_code == 400
    assert tid(response, "move-stock-errors")
    item.refresh_from_db()
    assert item.quantity == 3


def test_unknown_location_is_404(client_logged_in) -> None:
    assert client_logged_in.get(url("location_detail", 9999)).status_code == 404
