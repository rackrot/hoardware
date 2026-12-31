import re

import pytest
from django.db import OperationalError
from django.test import Client
from django.urls import reverse

from inventory.filters import PartTypeFilter
from inventory.models import AttributeDefinition, Category, PartType, StockItem
from inventory.services import catalog, stock
from inventory.tests.factories import (
    make_category,
    make_location,
    make_part,
    make_photo,
    make_stock,
)
from projects.services import projects as project_service
from projects.services import reservations

HX = {"HX-Request": "true"}


def names(qs) -> set[str]:
    return set(qs.values_list("name", flat=True))


def stocked_part(quantity: int = 5, **kwargs) -> PartType:
    part = make_part(**kwargs)
    stock.receive(part, make_location(), quantity)
    part.refresh_from_db()
    return part


def listed(client: Client, **params) -> set[str]:
    response = client.get(reverse("inventory:catalog_list"), params, headers=HX)
    assert response.status_code == 200
    return {row.name for row in response.context["page"].object_list}


# --- filters --------------------------------------------------------------


@pytest.mark.django_db
def test_filter_by_category_and_text() -> None:
    caps = make_category("Capacitors")
    res = make_category("Resistors")
    make_part(caps, "100nF ceramic")
    make_part(res, "10k metal film")
    base = PartType.objects.all()

    assert names(PartTypeFilter({"category": caps.pk}, queryset=base).qs) == {
        "100nF ceramic"
    }
    assert names(PartTypeFilter({"q": "METAL"}, queryset=base).qs) == {"10k metal film"}
    assert names(PartTypeFilter({"q": "capac"}, queryset=base).qs) == {"100nF ceramic"}


@pytest.mark.django_db
def test_filter_by_location_includes_subtree() -> None:
    shelf = make_location("Shelf")
    box = make_location("Box", parent=shelf)
    other = make_location("Other")
    in_box, on_shelf, elsewhere = make_part(), make_part(), make_part()
    make_stock(in_box, box)
    make_stock(on_shelf, shelf)
    make_stock(elsewhere, other)
    base = PartType.objects.all()

    found = PartTypeFilter({"location": shelf.pk}, queryset=base).qs

    assert set(found) == {in_box, on_shelf}
    assert set(PartTypeFilter({"location": box.pk}, queryset=base).qs) == {in_box}


@pytest.mark.django_db
def test_filter_low_stock_needs_a_minimum_and_a_shortfall() -> None:
    low = make_part(min_stock=10, on_hand=3)
    make_part(min_stock=10, on_hand=10)
    make_part(min_stock=None, on_hand=0)
    base = PartType.objects.all()

    assert set(PartTypeFilter({"low_stock": "on"}, queryset=base).qs) == {low}
    assert len(PartTypeFilter({}, queryset=base).qs) == 3


# --- list ------------------------------------------------------------------


@pytest.mark.django_db
def test_list_htmx_returns_fragment_and_direct_visit_full_page(
    client_logged_in: Client,
) -> None:
    make_part(name="Screw")
    url = reverse("inventory:catalog_list")

    fragment = client_logged_in.get(url, headers=HX)
    full = client_logged_in.get(url)

    assert b"<html" not in fragment.content
    assert b"Screw" in fragment.content
    assert b"<html" in full.content
    assert b"Screw" in full.content


@pytest.mark.django_db
def test_list_filters_apply_to_view(client_logged_in: Client) -> None:
    box = make_location("Box")
    low = make_part(name="Low", min_stock=10)
    ok = make_part(name="Fine")
    stock.receive(low, box, 2)
    stock.receive(ok, make_location("Elsewhere"), 4)

    assert listed(client_logged_in, low_stock="on") == {"Low"}
    assert listed(client_logged_in, location=box.pk) == {"Low"}
    assert listed(client_logged_in, q="fin") == {"Fine"}
    assert listed(client_logged_in, category=ok.category_id) == {"Fine"}


@pytest.mark.django_db
def test_list_ignores_garbage_filter_values(client_logged_in: Client) -> None:
    make_part(name="Screw")

    assert listed(client_logged_in, category="abc", location="999999") == {"Screw"}
    response = client_logged_in.get(reverse("inventory:catalog_list"), {"page": "zzz"})
    assert response.status_code == 200


@pytest.mark.django_db
def test_list_rows_show_the_photo_or_the_part_mark(client_logged_in: Client) -> None:
    pictured = make_part(name="Pictured")
    make_photo(pictured, is_primary=True)
    bare = make_part(name="Bare", mark="bolt")

    page = client_logged_in.get(reverse("inventory:catalog_list")).content.decode()

    assert f'src="/photos/part/{pictured.pk}/thumb/"' in page
    assert f'src="/photos/part/{bare.pk}/thumb/"' not in page
    assert 'href="#i-part-bolt"' in page


@pytest.mark.django_db
def test_list_search_matches_code_and_place_and_rows_show_the_place(
    client_logged_in: Client,
) -> None:
    garage = make_location("Garage")
    in_garage, elsewhere = make_part(name="Saw"), make_part(name="Drill")
    make_stock(in_garage, make_location("Bin A2", parent=garage), 3)
    make_stock(elsewhere, make_location("Attic"), 1)

    assert listed(client_logged_in, q="garage") == {"Saw"}
    assert listed(client_logged_in, q=elsewhere.code.lower()) == {"Drill"}
    page = client_logged_in.get(reverse("inventory:catalog_list")).content.decode()
    assert "Garage &gt; Bin A2" in page


# --- detail ----------------------------------------------------------------


@pytest.mark.django_db
def test_detail_shows_stock_totals_holders_and_gallery_container(
    client_logged_in: Client,
) -> None:
    part = stocked_part(10000, unit="g", min_stock=50000)
    project = project_service.create_project("Robot", [(part, 4000)])
    reservations.reserve(project)

    response = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk]))

    page = response.content.decode()
    assert response.context["row"]["on_hand"] == "10 g"
    assert response.context["row"]["reserved"] == "4 g"
    assert response.context["row"]["available"] == "6 g"
    assert response.context["row"]["low"] is True
    assert [h["line"].project for h in response.context["holders"]] == [project]
    assert 'data-testid="low-stock-flag"' in page
    # A reload on "photos-changed" would erase the gallery's success message.
    assert f'hx-get="/photos/part/{part.pk}/gallery/" hx-trigger="load" ' in page


@pytest.mark.django_db
def test_detail_of_missing_part_is_404(client_logged_in: Client) -> None:
    response = client_logged_in.get(reverse("inventory:part_detail", args=[999]))

    assert response.status_code == 404


# --- create and edit ---------------------------------------------------------


@pytest.fixture
def cat_with_attrs() -> Category:
    cat = catalog.create_category("Resistors")
    catalog.add_attribute(cat, "ohms", "Ohms", "integer", required=True)
    catalog.add_attribute(cat, "series", "Series", "choice", choices=["E12", "E24"])
    return cat


def create_url(cat: Category) -> str:
    return f"{reverse('inventory:part_create')}?category={cat.pk}"


@pytest.mark.django_db
def test_create_part_persists_converted_values(
    client_logged_in: Client, cat_with_attrs: Category
) -> None:
    response = client_logged_in.post(
        create_url(cat_with_attrs),
        {
            "name": "Metal film",
            "unit": "g",
            "min_stock": "1.5",
            "price": "0.25",
            "attr_ohms": "4700",
            "attr_series": "E24",
        },
    )

    part = PartType.objects.get(name="Metal film")
    assert response.status_code == 302
    assert response["Location"] == reverse("inventory:part_detail", args=[part.pk])
    assert part.category == cat_with_attrs
    assert part.attributes == {"ohms": 4700, "series": "E24"}
    assert part.min_stock == 1500
    assert part.price_micros == 250000


@pytest.mark.django_db
def test_create_part_with_invalid_attributes_shows_error_and_persists_nothing(
    client_logged_in: Client, cat_with_attrs: Category
) -> None:
    response = client_logged_in.post(
        create_url(cat_with_attrs),
        {"name": "Bad", "unit": "count", "attr_ohms": "lots"},
    )

    assert response.status_code == 200
    assert response.context["form"].errors["attr_ohms"] == ["must be a whole number"]
    assert not PartType.objects.exists()


@pytest.mark.django_db
def test_create_part_missing_required_attribute_persists_nothing(
    client_logged_in: Client, cat_with_attrs: Category
) -> None:
    response = client_logged_in.post(
        create_url(cat_with_attrs), {"name": "Bad", "unit": "count"}
    )

    assert response.status_code == 200
    assert "attr_ohms" in response.context["form"].errors
    assert not PartType.objects.exists()


@pytest.mark.django_db
def test_create_part_rejects_fractional_count_minimum(
    client_logged_in: Client, cat_with_attrs: Category
) -> None:
    response = client_logged_in.post(
        create_url(cat_with_attrs),
        {"name": "P", "unit": "count", "min_stock": "1.5", "attr_ohms": "1"},
    )

    assert "min_stock" in response.context["form"].errors
    assert not PartType.objects.exists()


@pytest.mark.django_db
def test_create_duplicate_name_is_a_form_error(
    client_logged_in: Client, cat_with_attrs: Category
) -> None:
    make_part(cat_with_attrs, "Dup")

    response = client_logged_in.post(
        create_url(cat_with_attrs),
        {"name": "dup", "unit": "count", "attr_ohms": "1"},
    )

    assert response.status_code == 200
    assert response.context["form"].errors
    assert PartType.objects.count() == 1


@pytest.mark.django_db
def test_create_without_category_offers_a_choice(client_logged_in: Client) -> None:
    make_category("Anything")

    response = client_logged_in.get(reverse("inventory:part_create"))

    assert response.status_code == 200
    assert b'data-testid="category-pick"' in response.content


@pytest.mark.django_db
def test_edit_updates_part_and_keeps_unit_locked_once_stocked(
    client_logged_in: Client,
) -> None:
    part = stocked_part(3, name="Old", unit="count")

    response = client_logged_in.post(
        reverse("inventory:part_edit", args=[part.pk]),
        {"name": "New", "unit": "g", "notes": "hi"},
    )

    part.refresh_from_db()
    assert response.status_code == 302
    assert (part.name, part.unit, part.notes) == ("New", "count", "hi")


@pytest.mark.django_db
def test_notes_too_long_for_a_csv_cell_are_refused(client_logged_in: Client) -> None:
    part = stocked_part(3, name="Old", unit="count")

    response = client_logged_in.post(
        reverse("inventory:part_edit", args=[part.pk]),
        {"name": "Old", "unit": "count", "notes": "x" * 10_001},
    )

    part.refresh_from_db()
    assert response.status_code != 302 and part.notes == ""


# --- stock forms -------------------------------------------------------------


@pytest.mark.django_db
def test_quick_use_takes_from_the_chosen_row(client_logged_in: Client) -> None:
    part = make_part()
    shelf = stock.receive(part, make_location("Shelf"), 5)
    box = stock.receive(part, make_location("Box"), 2)
    url = reverse("inventory:part_detail", args=[part.pk])
    assert client_logged_in.get(url).context["selected"] == box  # smallest

    response = post_stock(
        client_logged_in,
        "quick",
        part,
        {"quick-item": shelf.pk, "quick-do": "use-step"},
    )

    shelf.refresh_from_db()
    box.refresh_from_db()
    assert (shelf.quantity, box.quantity) == (4, 2)
    assert response.context["notice"] == f"Used 1 pcs of {part.name} from Shelf."
    assert response.context["selected"] == shelf
    assert response.context["moved"] == {
        "on_hand": "hw-down",
        "available": "hw-down",
        shelf.pk: "hw-down",
    }
    assert client_logged_in.get(url).context["moved"] == {}


@pytest.mark.django_db
def test_quick_use_of_reserved_stock_is_refused_on_the_page(
    client_logged_in: Client,
) -> None:
    part = stocked_part(2)
    item = part.stock_items.get()
    reservations.reserve(project_service.create_project("Amp", [(part, 2)]))

    response = post_stock(
        client_logged_in,
        "quick",
        part,
        {"quick-item": item.pk, "quick-do": "use-step"},
    )

    assert response.status_code == 422
    assert b"reserved by Amp" in response.content
    item.refresh_from_db()
    assert item.quantity == 2


@pytest.mark.django_db
def test_quick_use_of_another_parts_row_says_why(client_logged_in: Client) -> None:
    part = stocked_part(2)
    other = stocked_part(3).stock_items.get()

    response = post_stock(
        client_logged_in,
        "quick",
        part,
        {"quick-item": other.pk, "quick-do": "use-step"},
    )

    assert response.status_code == 422
    assert b'data-testid="error-quick-item"' in response.content
    other.refresh_from_db()
    assert other.quantity == 3


@pytest.mark.django_db
def test_detail_bins_mark_the_open_one_and_an_empty_sibling(
    client_logged_in: Client,
) -> None:
    cabinet = make_location("Cabinet")
    open_bin = make_location("A1", cabinet)
    make_location("A2", cabinet)
    part = make_part(category=make_category("Fasteners"))
    stock.receive(part, open_bin, 1)

    response = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk]))

    bins = response.context["bins"]
    assert [(b["name"], b["category"], b["open"]) for b in bins] == [
        ("A1", "Fasteners", True),
        ("A2", "Empty", False),
    ]
    assert response.content.count(b'aria-current="true"') == 1


def post_stock(client: Client, name: str, part: PartType, data: dict):
    return client.post(
        reverse(f"inventory:part_stock_{name}", args=[part.pk]), data, headers=HX
    )


def quick_use(client: Client, part: PartType):
    item = part.stock_items.get()
    return post_stock(
        client, "quick", part, {"quick-item": item.pk, "quick-do": "use-step"}
    )


@pytest.mark.django_db
def test_undo_from_the_toast_reverts_only_that_write(client_logged_in: Client) -> None:
    part = stocked_part(5)
    quick_use(client_logged_in, part)
    second = quick_use(client_logged_in, part)
    undo_url = reverse("audit:undo", args=[second.context["event_id"]])
    assert f'hx-post="{undo_url}"'.encode() in second.content

    response = client_logged_in.post(undo_url, headers=HX)

    assert response.headers["HX-Refresh"] == "true"
    assert part.stock_items.get().quantity == 4

    again = client_logged_in.post(undo_url, headers=HX)

    assert again.status_code == 409
    detail = reverse("audit:detail", args=[second.context["event_id"]])
    assert f'href="{detail}"'.encode() in again.content


@pytest.mark.django_db
def test_a_write_that_changed_nothing_offers_no_undo(client_logged_in: Client) -> None:
    part = stocked_part(5)
    item = part.stock_items.get()

    response = post_stock(
        client_logged_in, "set", part, {"set-item": item.pk, "set-quantity": "5"}
    )

    assert response.context["notice"]
    assert response.context["event_id"] is None
    assert b"/undo/" not in response.content


@pytest.mark.django_db
def test_receive_returns_refreshed_stock_section(client_logged_in: Client) -> None:
    part = make_part(unit="g")
    where = make_location("Drawer")

    response = post_stock(
        client_logged_in,
        "receive",
        part,
        {"receive-location": where.pk, "receive-quantity": "2.5"},
    )

    part.refresh_from_db()
    assert response.status_code == 200
    assert b"<html" not in response.content
    assert part.on_hand == 2500
    assert StockItem.objects.get(part_type=part).quantity == 2500
    assert response.context["row"]["on_hand"] == "2.5 g"


@pytest.mark.django_db
def test_receive_rejects_bad_quantity_without_writing(
    client_logged_in: Client,
) -> None:
    part = make_part(unit="count")
    where = make_location()

    response = post_stock(
        client_logged_in,
        "receive",
        part,
        {"receive-location": where.pk, "receive-quantity": "1.5"},
    )

    assert response.status_code == 422
    assert response.context["receive_form"].errors["quantity"]
    assert not StockItem.objects.exists()


@pytest.mark.django_db
def test_adjust_removes_stock(client_logged_in: Client) -> None:
    part = stocked_part(5)
    item = part.stock_items.get()

    post_stock(
        client_logged_in,
        "adjust",
        part,
        {"adjust-item": item.pk, "adjust-delta": "-2", "adjust-reason": "used"},
    )

    item.refresh_from_db()
    part.refresh_from_db()
    assert (item.quantity, part.on_hand) == (3, 3)


@pytest.mark.django_db
def test_adjust_below_zero_shows_error_and_leaves_quantity(
    client_logged_in: Client,
) -> None:
    part = stocked_part(5)
    item = part.stock_items.get()

    response = post_stock(
        client_logged_in, "adjust", part, {"adjust-item": item.pk, "adjust-delta": "-6"}
    )

    item.refresh_from_db()
    part.refresh_from_db()
    assert response.status_code == 422
    assert response.context["adjust_form"].non_field_errors()
    assert (item.quantity, part.on_hand) == (5, 5)


@pytest.mark.django_db
def test_adjust_below_reserved_shows_error_and_leaves_quantity(
    client_logged_in: Client,
) -> None:
    part = stocked_part(5)
    reservations.reserve(project_service.create_project("P", [(part, 4)]))
    item = part.stock_items.get()

    response = post_stock(
        client_logged_in, "adjust", part, {"adjust-item": item.pk, "adjust-delta": "-2"}
    )

    item.refresh_from_db()
    part.refresh_from_db()
    assert "reserved" in response.context["adjust_form"].non_field_errors()[0]
    assert (item.quantity, part.on_hand, part.reserved) == (5, 5, 4)


@pytest.mark.django_db
def test_adjust_cannot_target_another_parts_stock(client_logged_in: Client) -> None:
    part = stocked_part(5)
    other_item = stocked_part(7).stock_items.get()

    response = post_stock(
        client_logged_in,
        "adjust",
        part,
        {"adjust-item": other_item.pk, "adjust-delta": "-1"},
    )

    other_item.refresh_from_db()
    assert "item" in response.context["adjust_form"].errors
    assert other_item.quantity == 7


@pytest.mark.django_db
def test_set_quantity_recounts(client_logged_in: Client) -> None:
    part = stocked_part(5)
    item = part.stock_items.get()

    post_stock(
        client_logged_in, "set", part, {"set-item": item.pk, "set-quantity": "9"}
    )

    item.refresh_from_db()
    assert item.quantity == 9


@pytest.mark.django_db
def test_stock_form_without_htmx_redirects_on_success(client_logged_in: Client) -> None:
    part = make_part()
    where = make_location()

    response = client_logged_in.post(
        reverse("inventory:part_stock_receive", args=[part.pk]),
        {"receive-location": where.pk, "receive-quantity": "3"},
    )

    assert response.status_code == 302
    assert StockItem.objects.get(part_type=part).quantity == 3


@pytest.mark.django_db
def test_busy_database_is_a_503(client_logged_in: Client, monkeypatch) -> None:
    part = make_part()
    where = make_location()

    def locked(*args, **kwargs):
        raise OperationalError("database is locked")

    monkeypatch.setattr(stock, "receive", locked)

    response = post_stock(
        client_logged_in,
        "receive",
        part,
        {"receive-location": where.pk, "receive-quantity": "3"},
    )

    assert response.status_code == 503
    assert b"database is busy" in response.content
    assert b'id="stock-status"' in response.content
    assert b"<html" not in response.content


@pytest.mark.django_db
def test_busy_before_the_view_leaves_the_page_and_shows_a_toast(
    client_logged_in: Client, monkeypatch
) -> None:
    """htmx swaps 503 bodies, so the refusal must not land in the form's own target."""

    def locked(*args, **kwargs):
        raise OperationalError("database is locked")

    monkeypatch.setattr("core.middleware.transaction.atomic", locked)
    part = make_part()

    response = post_stock(client_logged_in, "receive", part, {})

    assert response.status_code == 503
    assert response["HX-Retarget"] == "#toast"
    assert response["HX-Reswap"] == "innerHTML"
    assert response["HX-Reselect"] == "#busy-toast"  # beats an inherited hx-select
    assert b"database is busy" in response.content


@pytest.mark.django_db
def test_stock_form_error_without_htmx_is_a_422_page(client_logged_in: Client) -> None:
    part = make_part(unit="count")

    response = client_logged_in.post(
        reverse("inventory:part_stock_receive", args=[part.pk]),
        {"receive-location": "", "receive-quantity": "x"},
    )

    assert response.status_code == 422
    assert b"<html" in response.content


@pytest.mark.django_db
def test_error_keeps_values_typed_in_the_other_forms(client_logged_in: Client) -> None:
    part = stocked_part(5)
    item = part.stock_items.get()

    response = post_stock(
        client_logged_in,
        "adjust",
        part,
        {
            "adjust-item": item.pk,
            "adjust-delta": "-6",
            "receive-quantity": "42",
            "set-quantity": "7",
        },
    )

    assert response.context["receive_form"]["quantity"].value() == "42"
    assert response.context["set_form"]["quantity"].value() == "7"


@pytest.mark.django_db
def test_read_only_session_gets_403_section(
    client_logged_in: Client, monkeypatch
) -> None:
    from django.core.exceptions import PermissionDenied

    part = make_part()
    where = make_location()

    def refused(*args, **kwargs):
        raise PermissionDenied("This session is read-only.")

    monkeypatch.setattr(stock, "receive", refused)

    response = post_stock(
        client_logged_in,
        "receive",
        part,
        {"receive-location": where.pk, "receive-quantity": "3"},
    )

    assert response.status_code == 403
    assert b"read-only" in response.content
    assert not StockItem.objects.exists()


@pytest.mark.django_db
def test_location_options_are_full_paths_sorted(client_logged_in: Client) -> None:
    garage = make_location("Garage")
    shelf = make_location("Shelf 2", parent=garage)
    make_location("Box", parent=shelf)
    attic = make_location("Attic")
    make_location("Box", parent=attic)
    part = make_part()

    response = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk]))

    labels = [
        label
        for _, label in response.context["receive_form"].fields["location"].choices
    ][1:]
    assert labels == [
        "Attic",
        "Attic > Box",
        "Garage",
        "Garage > Shelf 2",
        "Garage > Shelf 2 > Box",
        "Unsorted",
    ]


@pytest.mark.django_db
def test_location_filter_options_are_full_paths(client_logged_in: Client) -> None:
    a = make_location("Garage")
    make_location("Box", parent=a)

    response = client_logged_in.get(reverse("inventory:catalog_list"))

    labels = [
        label for _, label in response.context["filter"].form.fields["location"].choices
    ][1:]
    assert labels == ["Garage", "Garage > Box", "Unsorted"]


@pytest.mark.django_db
def test_huge_search_text_does_not_crash(client_logged_in: Client) -> None:
    make_part(name="Screw")

    response = client_logged_in.get(
        reverse("inventory:catalog_list"), {"q": "a" * 50000}
    )

    assert response.status_code == 200


@pytest.mark.django_db
def test_history_restore_request_gets_the_full_page(client_logged_in: Client) -> None:
    make_part(name="Screw")

    response = client_logged_in.get(
        reverse("inventory:catalog_list"),
        headers={**HX, "HX-History-Restore-Request": "true"},
    )

    assert b"<html" in response.content


@pytest.mark.django_db
def test_edit_keeps_values_stored_under_deleted_definitions(
    client_logged_in: Client, cat_with_attrs: Category
) -> None:
    part = make_part(cat_with_attrs, "R", attributes={"ohms": 100, "old": "keep"})

    response = client_logged_in.post(
        reverse("inventory:part_edit", args=[part.pk]),
        {"name": "R", "unit": "count", "attr_ohms": "220"},
    )

    part.refresh_from_db()
    assert response.status_code == 302
    assert part.attributes == {"ohms": 220, "old": "keep"}


@pytest.mark.django_db
def test_stock_writes_require_post(client_logged_in: Client) -> None:
    part = make_part()

    response = client_logged_in.get(
        reverse("inventory:part_stock_receive", args=[part.pk])
    )

    assert response.status_code == 405


# --- categories and attributes -----------------------------------------------


@pytest.mark.django_db
def test_category_create_and_duplicate_name_error(client_logged_in: Client) -> None:
    url = reverse("inventory:category_list")

    created = client_logged_in.post(url, {"name": "Fuses"})
    duplicate = client_logged_in.post(url, {"name": "fuses"})

    assert created.status_code == 302
    assert duplicate.status_code == 200
    assert duplicate.context["form"].errors
    assert Category.objects.filter(name__iexact="fuses").count() == 1


@pytest.mark.django_db
def test_category_with_parts_cannot_be_deleted(client_logged_in: Client) -> None:
    cat = make_category()
    make_part(cat)

    response = client_logged_in.post(
        reverse("inventory:category_delete", args=[cat.pk]), follow=True
    )

    assert Category.objects.filter(pk=cat.pk).exists()
    assert any("part types" in str(m) for m in response.context["messages"])


@pytest.mark.django_db
def test_empty_category_is_deleted(client_logged_in: Client) -> None:
    cat = make_category()

    client_logged_in.post(reverse("inventory:category_delete", args=[cat.pk]))

    assert not Category.objects.filter(pk=cat.pk).exists()


@pytest.mark.django_db
def test_attribute_add_edit_and_delete(client_logged_in: Client) -> None:
    cat = make_category()

    added = client_logged_in.post(
        reverse("inventory:attribute_add", args=[cat.pk]),
        {"key": "color", "label": "Colour", "type": "choice", "choices": "red\nblue\n"},
    )
    defn = AttributeDefinition.objects.get(category=cat, key="color")
    edited = client_logged_in.post(
        reverse("inventory:attribute_edit", args=[defn.pk]),
        {"label": "Color", "type": "choice", "choices": "red\nblue\ngreen"},
    )
    defn.refresh_from_db()
    client_logged_in.post(reverse("inventory:attribute_delete", args=[defn.pk]))

    assert (added.status_code, edited.status_code) == (302, 302)
    assert (defn.label, defn.choices) == ("Color", ["red", "blue", "green"])
    assert not AttributeDefinition.objects.filter(pk=defn.pk).exists()


@pytest.mark.django_db
def test_attribute_without_choices_for_choice_type_is_a_form_error(
    client_logged_in: Client,
) -> None:
    cat = make_category()

    response = client_logged_in.post(
        reverse("inventory:attribute_add", args=[cat.pk]),
        {"key": "color", "label": "Colour", "type": "choice"},
    )

    assert response.status_code == 200
    assert response.context["attribute_form"].errors
    assert not cat.attribute_definitions.exists()


@pytest.mark.django_db
def test_locked_attribute_type_change_is_a_form_error(
    client_logged_in: Client, cat_with_attrs: Category
) -> None:
    make_part(cat_with_attrs, "R1", attributes={"ohms": 100})
    defn = cat_with_attrs.attribute_definitions.get(key="ohms")

    response = client_logged_in.post(
        reverse("inventory:attribute_edit", args=[defn.pk]),
        {"label": "Ohms", "type": "text"},
    )

    defn.refresh_from_db()
    assert response.status_code == 200
    assert response.context["form"].non_field_errors()
    assert defn.type == "integer"


# --- authorization -----------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name",
    [
        "catalog_list",
        "part_create",
        "category_list",
    ],
)
def test_anonymous_is_redirected_to_login(client: Client, name: str) -> None:
    response = client.get(reverse(f"inventory:{name}"))

    assert response.status_code == 302
    assert response["Location"].startswith("/accounts/login/")


@pytest.mark.django_db
def test_anonymous_cannot_write_stock(client: Client) -> None:
    part = make_part()
    where = make_location()

    response = post_stock(
        client, "receive", part, {"receive-location": where.pk, "receive-quantity": "3"}
    )

    assert response.headers["HX-Redirect"] == "/accounts/login/"
    assert not StockItem.objects.exists()


def test_stock_rows_in_like_named_bins_show_full_paths(
    client_logged_in: Client,
) -> None:
    part = make_part()
    for shelf in ("Shelf 1", "Shelf 2"):
        stock.receive(part, make_location("Bin A", make_location(shelf)), 10)

    response = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk]))
    choices = response.context["adjust_form"].fields["item"].choices
    labels = client_logged_in.get(reverse("inventory:labels"), {"kind": "item"})

    for text in (
        " ".join(str(label) for _, label in choices),
        " ".join(c["name"] for c in labels.context["choices"]),
        response.content.decode()
        .split('data-testid="stock-table"')[1]
        .split("</table>")[0],
    ):
        text = text.replace("&gt;", ">")
        assert "Shelf 1 > Bin A" in text
        assert "Shelf 2 > Bin A" in text


def test_part_edit_shows_a_round_price_in_plain_notation(
    client_logged_in: Client,
) -> None:
    part = make_part(price_micros=2500_000_000)

    response = client_logged_in.get(reverse("inventory:part_edit", args=[part.pk]))

    assert response.context["form"]["price"].value() == "2500"


def test_categories_are_listed_by_name_ignoring_case(client_logged_in: Client) -> None:
    for name in ("sensors", "Cables", "bolts"):
        make_category(name)

    response = client_logged_in.get(reverse("inventory:category_list"))

    names = [c.name for c in response.context["categories"]]
    assert names == ["bolts", "Cables", "sensors"]


def test_use_buttons_are_disabled_when_everything_is_reserved(
    client_logged_in: Client,
) -> None:
    part = stocked_part(5)

    def disabled() -> set[str]:
        page = client_logged_in.get(
            reverse("inventory:part_detail", args=[part.pk])
        ).content.decode()
        return {
            testid
            for testid in ("quick-use", "quick-use-amount", "quick-add")
            if re.search(rf'data-testid="{testid}"[^>]*\sdisabled[\s>]', page)
        }

    assert disabled() == set()
    project = project_service.create_project("Holder", [(part, 5)])
    reservations.reserve(project)
    assert disabled() == {"quick-use", "quick-use-amount"}


@pytest.mark.django_db
def test_amounts_in_another_unit_are_converted(client_logged_in: Client) -> None:
    tube = make_part(unit="ft")
    stock.receive(tube, make_location(), 10_000_000)
    item = tube.stock_items.get()
    quick = {"quick-item": item.pk, "quick-amount": "6", "quick-amount_unit": "in"}

    response = post_stock(client_logged_in, "quick", tube, quick | {"quick-do": "use"})
    item.refresh_from_db()
    assert item.quantity == 9_500_000
    assert 'value="in" selected' in response.text  # the next amount reads the same

    post_stock(client_logged_in, "quick", tube, quick | {"quick-do": "use-step"})
    item.refresh_from_db()
    assert item.quantity == 8_500_000  # the step button is in the part's unit

    del quick["quick-amount_unit"]  # a form sent before the dropdown existed
    post_stock(client_logged_in, "quick", tube, quick | {"quick-do": "use"})
    item.refresh_from_db()
    assert item.quantity == 2_500_000


@pytest.mark.django_db
def test_the_rest_in_a_coarser_unit_empties_the_row(client_logged_in: Client) -> None:
    oil = make_part(unit="fl_oz")
    stock.receive(oil, make_location(), 10_000_000)
    item = oil.stock_items.get()

    # 10 fl oz reads as 0.295735 L, which alone converts to 9.99999 fl oz.
    data = {"set-item": item.pk, "set-quantity": "10", "set-quantity_unit": "fl_oz"}
    post_stock(client_logged_in, "set", oil, data)
    data = {
        "adjust-item": item.pk,
        "adjust-delta": "-0.295735",
        "adjust-delta_unit": "l",
    }
    post_stock(client_logged_in, "adjust", oil, data)

    item.refresh_from_db()
    assert item.quantity == 0


@pytest.mark.django_db
def test_part_form_keeps_and_converts_the_minimums_unit(
    client_logged_in: Client,
) -> None:
    cat = make_category()
    data = {"name": "", "unit": "ft", "min_stock": "6", "min_stock_unit": "in"}

    refused = client_logged_in.post(create_url(cat), data)
    assert 'value="in" selected' in refused.text
    client_logged_in.post(create_url(cat), data | {"name": "Tube"})

    part = PartType.objects.get(name="Tube")
    assert part.min_stock == 500_000
    # A form that chooses the part fetches its units.
    url = reverse("inventory:unit_select")
    options = client_logged_in.get(url, {"name": "quantity_unit", "part": part.pk})
    assert 'value="in"' in options.text


@pytest.mark.django_db
def test_changing_the_part_never_rereads_a_typed_amount(
    client_logged_in: Client,
) -> None:
    feet = make_part(name="Tube", unit="ft")
    metres = make_part(name="Wire", unit="m")
    screws = make_part(name="Screw", unit="count")
    typed = {"quantity": "6", "quantity_unit": "in"}

    def fetched(url: str, **params) -> str:
        return client_logged_in.get(reverse(url), typed | params).text

    for part in (metres, screws):  # a unit it lacks stays, so saving is refused
        options = fetched(
            "inventory:unit_select", name="quantity_unit", part=str(part.pk)
        )
        assert 'value="in" selected' in options
    assert 'value="in" selected' in fetched("projects:part_search", q="Wire")
    empty = fetched(
        "inventory:unit_select", name="quantity_unit", part=screws.pk, quantity=""
    )
    assert 'value="in"' not in empty  # nothing typed: the new part's own unit
    # A part with one unit still says which unit the number was typed in.
    typed = {"quantity": "6", "quantity_unit": "count"}
    options = fetched("inventory:unit_select", name="quantity_unit", part=str(feet.pk))
    assert 'value="count" selected' in options


def bottles(client: Client) -> PartType:
    part = make_part(
        tracked_individually=True,
        unit="fl_oz",
        container="bottle",
        container_size=24_000_000,
    )
    data = {"receive-location": make_location().pk, "receive-count": "2"}
    post_stock(client, "receive", part, data | {"receive-size": "24"})
    return part


@pytest.mark.django_db
def test_a_size_typed_in_another_unit_makes_a_tracked_container_part(
    client_logged_in: Client,
) -> None:
    data = {
        "name": "Alcohol",
        "unit": "fl_oz",
        "container": "bottle",
        "container_size": "1",  # and the tracking box left unticked
        "container_size_unit": "qt",
    }
    client_logged_in.post(create_url(make_category()), data)

    part = PartType.objects.get(name="Alcohol")
    assert part.tracked_individually
    assert part.container_size == 32_000_000


@pytest.mark.django_db
def test_an_emptied_bottle_gives_way_to_the_next(client_logged_in: Client) -> None:
    part = bottles(client_logged_in)
    first, second = part.stock_items.order_by("pk")
    quick = {"quick-item": first.pk, "quick-amount": "24", "quick-do": "use"}

    response = post_stock(client_logged_in, "quick", part, quick)

    assert response.context["selected"] == second
    assert [entry["quantity"] for entry in response.context["items"]] == [
        "24 of 24 fl oz"
    ]
    assert response.context["container_count"] == 1
    recount = response.context["set_form"]["item"]
    # The emptied one stays correctable, but the form opens on the next.
    assert [
        str(choice.data["value"]) for choice in recount if choice.data["selected"]
    ] == [str(second.pk)]


@pytest.mark.django_db
def test_a_refused_recount_keeps_a_bottle_emptied_meanwhile(
    client_logged_in: Client,
) -> None:
    part = bottles(client_logged_in)
    first = part.stock_items.order_by("pk").first()
    stock.set_quantity(first, 0)  # in another tab
    data = {"set-item": first.pk, "set-quantity": "lots"}

    response = post_stock(client_logged_in, "set", part, data)

    # Dropping it from the list would have the browser recount another bottle.
    assert f'value="{first.pk}" selected' in response.text


@pytest.mark.django_db
def test_a_form_for_an_undone_bottle_selects_no_other(client_logged_in: Client) -> None:
    part = bottles(client_logged_in)
    data = {"receive-location": make_location().pk, "receive-count": "1"}
    received = post_stock(
        client_logged_in, "receive", part, data | {"receive-size": "24"}
    )
    gone = part.stock_items.order_by("pk").last().pk
    undo_url = reverse("audit:undo", args=[received.context["event_id"]])
    client_logged_in.post(undo_url, headers=HX)

    recount = post_stock(
        client_logged_in, "set", part, {"set-item": gone, "set-quantity": "3"}
    )
    quick = {"quick-item": gone, "quick-amount": "3", "quick-do": "use"}
    used = post_stock(client_logged_in, "quick", part, quick)

    # A select with nothing selected shows its first option, so that must be blank.
    for response, name in ((recount, "set-item"), (used, "quick-item")):
        select = re.search(
            rf'<select[^>]*name="{name}".*?</select>', response.text, re.S
        )
        options = re.findall(r'<option value="(\d*)"( selected)?', select[0])
        assert options[0][0] == ""
        assert not [value for value, selected in options if selected and value]
