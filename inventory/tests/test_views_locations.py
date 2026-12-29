import pytest
from django.test import Client
from django.urls import reverse

from inventory.filters import PartTypeFilter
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
    a_ctx = client_logged_in.get(url("location_detail", bin_a.pk)).context
    b_ctx = client_logged_in.get(url("location_detail", bin_b.pk)).context
    assert [lot["item"].quantity for lot in a_ctx["lots"]] == [30]
    assert [lot["item"].quantity for lot in b_ctx["lots"]] == [12]
    part.refresh_from_db()
    assert part.on_hand == 42
    roots = client_logged_in.get(url("location_tree")).context["roots"]
    shelf_node = next(n for n in roots if n["loc"] == shelf)
    assert (shelf_node["part_count"], shelf_node["row_count"]) == (1, 2)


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
    assert response.status_code == 422  # swapped by the global htmx config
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


def htmx_post(client, target: str, data: dict):
    return client.post(target, data, HTTP_HX_REQUEST="true")


def test_htmx_move_success_returns_fragment_and_persists(client_logged_in) -> None:
    part = make_part()
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    item = stock.receive(part, src, 10)
    response = htmx_post(
        client_logged_in,
        url("location_move_stock", dst.pk),
        {"item": item.pk, "quantity": "10"},
    )
    assert response.status_code == 200
    assert "<html" not in response.content.decode()
    assert response.context["notice"]
    assert [lot["item"].quantity for lot in response.context["lots"]] == [10]


def test_tracked_instance_moves_whole_and_rejects_partial(client_logged_in) -> None:
    part = make_part(tracked_individually=True)
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    item = stock.receive(part, src, 5, label="spool 1")
    bad = client_logged_in.post(
        url("location_move_stock", dst.pk), {"item": item.pk, "quantity": "2"}
    )
    assert bad.status_code == 400
    item.refresh_from_db()
    assert item.location == src
    ok = client_logged_in.post(url("location_move_stock", dst.pk), {"item": item.pk})
    assert ok.status_code == 302
    item.refresh_from_db()
    assert (item.location, item.quantity) == (dst, 5)


def test_reserved_stock_error_is_mapped_not_500(client_logged_in, monkeypatch) -> None:
    part = make_part()
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    item = stock.receive(part, src, 5)

    def refuse(*args, **kwargs):
        raise stock.ReservedStock("held by a project")

    monkeypatch.setattr(stock, "move", refuse)
    response = htmx_post(
        client_logged_in, url("location_move_stock", dst.pk), {"item": item.pk}
    )
    assert response.status_code == 422
    assert tid(response, "move-stock-errors")


@pytest.mark.parametrize("bad", ["abc", "99999999999999999999999999", "-1", ""])
def test_move_stock_bad_item_ids_are_form_errors(client_logged_in, bad) -> None:
    dst = location_service.create_location("Dst")
    response = client_logged_in.post(url("location_move_stock", dst.pk), {"item": bad})
    assert response.status_code == 400
    assert tid(response, "move-stock-errors")


def test_huge_location_id_is_404(client_logged_in) -> None:
    assert client_logged_in.get(url("location_detail", 10**30)).status_code == 404


def test_anonymous_move_stock_post_changes_nothing(client) -> None:
    part = make_part()
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    item = stock.receive(part, src, 5)
    response = client.post(url("location_move_stock", dst.pk), {"item": item.pk})
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]
    item.refresh_from_db()
    assert item.location == src


def test_csrf_is_enforced(user) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    loc = location_service.create_location("Shop")
    response = client.post(url("location_rename", loc.pk), {"name": "Other"})
    assert response.status_code == 403
    loc.refresh_from_db()
    assert loc.name == "Shop"


def test_move_to_same_location_is_neutral_and_changes_nothing(
    client_logged_in,
) -> None:
    part = make_part()
    here = location_service.create_location("Here")
    item = stock.receive(part, here, 5)
    response = htmx_post(
        client_logged_in, url("location_move_stock", here.pk), {"item": item.pk}
    )
    assert response.status_code == 200
    assert response.context["notice"] == "That stock is already stored here."
    item.refresh_from_db()
    assert (item.location, item.quantity) == (here, 5)
    assert StockItem.objects.count() == 1


def test_candidates_are_filtered_by_search_and_flag_truncation(
    client_logged_in, monkeypatch
) -> None:
    dst = location_service.create_location("Dst")
    src = location_service.create_location("Src")
    for name in ("Resistor", "Capacitor", "Resistor pack"):
        stock.receive(make_part(name=name), src, 1)
    response = client_logged_in.get(url("location_detail", dst.pk), {"q": "resis"})
    names = {c["item"].part_type.name for c in response.context["candidates"]}
    assert names == {"Resistor", "Resistor pack"}
    assert not response.context["truncated"]
    monkeypatch.setattr("inventory.views_locations.MOVE_CANDIDATE_LIMIT", 1)
    response = client_logged_in.get(url("location_detail", dst.pk))
    assert len(response.context["candidates"]) == 1
    assert response.context["truncated"]


def test_htmx_search_returns_fragment(client_logged_in) -> None:
    dst = location_service.create_location("Dst")
    response = client_logged_in.get(
        url("location_detail", dst.pk), {"q": "x"}, HTTP_HX_REQUEST="true"
    )
    assert response.status_code == 200
    assert "<html" not in response.content.decode()


def test_pickers_use_full_path_and_are_sorted(client_logged_in) -> None:
    shop = location_service.create_location("Shop")
    shelf = location_service.create_location("Shelf", shop)
    location_service.create_location("bin", shelf)
    garage = location_service.create_location("Garage")
    location_service.create_location("Shelf", garage)
    response = client_logged_in.get(url("location_detail", garage.pk))
    labels = [t["label"] for t in response.context["move_targets"]]
    assert "Shop > Shelf > bin" in labels
    assert labels == sorted(labels, key=str.casefold)
    assert len(set(labels)) == len(labels)


def test_tree_and_children_are_alphabetical(client_logged_in) -> None:
    root = location_service.create_location("Root")
    for name in ("beta", "Alpha", "gamma"):
        location_service.create_location(name, root)
    response = client_logged_in.get(url("location_detail", root.pk))
    assert [c.name for c in response.context["children"]] == ["Alpha", "beta", "gamma"]
    tree = client_logged_in.get(url("location_tree")).context["roots"]
    node = next(n for n in tree if n["loc"] == root)
    assert [c["loc"].name for c in node["children"]] == ["Alpha", "beta", "gamma"]
    names = [n["loc"].name.casefold() for n in tree]
    assert names == sorted(names)


def test_detail_create_error_keeps_typed_value(client_logged_in) -> None:
    root = location_service.create_location("Root")
    location_service.create_location("Dup", root)
    response = client_logged_in.post(
        url("location_create"), {"name": "Dup", "parent": root.pk}
    )
    assert response.status_code == 400
    assert response.context["forms"]["create"].data["name"] == "Dup"


def test_emptied_stock_rows_are_hidden(client_logged_in) -> None:
    part, spools = make_part(), make_part(tracked_individually=True)
    src = location_service.create_location("Src")
    dst = location_service.create_location("Dst")
    lot = stock.receive(part, src, 5)
    spool = stock.receive(spools, src, 5)
    stock.set_quantity(lot, 0)
    stock.set_quantity(spool, 0)

    tree = client_logged_in.get(url("location_tree")).context["roots"]
    assert {(n["part_count"], n["row_count"]) for n in tree} == {(0, 0)}
    assert client_logged_in.get(url("location_detail", src.pk)).context["lots"] == []
    # An empty tracked item can still be moved; an empty lot cannot.
    move_here = client_logged_in.get(url("location_detail", dst.pk))
    assert [c["item"] for c in move_here.context["candidates"]] == [spool]
    assert not PartTypeFilter({"location": src.pk}).qs.exists()

    detail = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk]))
    assert detail.context["items"] == []
    # An emptied row can still be recounted.
    assert list(detail.context["set_form"].fields["item"].queryset) == [lot]
    assert tid(detail, "set-form")


def test_rename_and_move_say_what_changed(client_logged_in) -> None:
    shelf = location_service.create_location("Shelf")
    bench = location_service.create_location("Bench")
    response = client_logged_in.post(
        url("location_rename", shelf.pk), {"name": "Box"}, follow=True
    )
    assert [str(m) for m in response.context["messages"]] == ["Renamed Shelf to Box."]
    response = client_logged_in.post(
        url("location_move", shelf.pk), {"parent": bench.pk}, follow=True
    )
    assert [str(m) for m in response.context["messages"]] == [
        "Moved Box from the top level to Bench."
    ]


def test_unchanged_move_of_stock_without_script_is_a_toast(client_logged_in) -> None:
    here = location_service.create_location("Here")
    item = stock.receive(make_part(), here, 5)
    response = client_logged_in.post(
        url("location_move_stock", here.pk), {"item": item.pk}, follow=True
    )
    assert tid(response, "toast")
    assert not tid(response, "toast-undo")
    assert 'class="hw-notice"' not in response.content.decode()
