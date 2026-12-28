import re

import pytest
from django.core.exceptions import ValidationError

from inventory.models import Category, Location, PartType, make_code
from inventory.tests.factories import make_location, make_part, make_stock

CODE = r"{prefix}[A-Z2-7]{{8}}"


def test_root_location_unsorted_exists_after_migrations(db):
    root = Location.objects.get(name="Unsorted")
    assert root.parent is None
    assert root.path == f"/{root.pk}/"
    assert re.fullmatch(CODE.format(prefix="L"), root.code)


def test_location_path_for_nested_create(db):
    shelf = make_location("Shelf")
    box = make_location("Box", parent=shelf)
    bin_ = make_location("Bin", parent=box)
    assert shelf.path == f"/{shelf.pk}/"
    assert box.path == f"/{shelf.pk}/{box.pk}/"
    assert bin_.path == f"/{shelf.pk}/{box.pk}/{bin_.pk}/"
    bin_.refresh_from_db()
    assert bin_.path == f"/{shelf.pk}/{box.pk}/{bin_.pk}/"


def test_location_path_is_not_rewritten_by_later_saves(db):
    shelf = make_location("Shelf")
    shelf.name = "Renamed"
    shelf.save()
    shelf.refresh_from_db()
    assert shelf.path == f"/{shelf.pk}/"


def test_codes_are_prefixed_and_unique(db):
    parts = [make_part() for _ in range(20)]
    location = make_location()
    items = [
        make_stock(parts[0], make_location(), 1, is_instance=True) for _ in range(20)
    ]
    assert all(re.fullmatch(CODE.format(prefix="P"), p.code) for p in parts)
    assert re.fullmatch(CODE.format(prefix="L"), location.code)
    assert all(re.fullmatch(CODE.format(prefix="I"), i.code) for i in items)
    codes = [p.code for p in parts] + [i.code for i in items]
    assert len(set(codes)) == len(codes)


def test_make_code_uses_given_prefix_and_is_random():
    codes = {make_code("X") for _ in range(100)}
    assert len(codes) == 100
    assert all(re.fullmatch(CODE.format(prefix="X"), c) for c in codes)


def test_part_defaults(db):
    part = make_part()
    assert (part.on_hand, part.reserved, part.attributes) == (0, 0, {})


@pytest.mark.parametrize(
    "url", ["ftp://example.com/x", "javascript:alert(1)", "not a url"]
)
def test_supplier_url_allows_only_http_and_https(db, url):
    part = make_part(supplier_url=url)
    with pytest.raises(ValidationError) as excinfo:
        part.full_clean(exclude=["category"])
    assert "supplier_url" in excinfo.value.message_dict


@pytest.mark.parametrize("url", ["http://example.com/x", "https://example.com/x"])
def test_supplier_url_accepts_http_and_https(db, url):
    make_part(supplier_url=url).full_clean(exclude=["category"], validate_unique=False)


def test_duplicate_names_are_refused_without_naming_the_constraint(db):
    part = make_part(name="Resistor")
    make_location("Shelf")
    duplicates = [
        Category(name=part.category.name.upper()),
        PartType(category=part.category, name="resistor", unit=part.unit),
        Location(name="Shelf"),
    ]

    for duplicate in duplicates:
        with pytest.raises(ValidationError) as refused:
            duplicate.validate_constraints()

        (message,) = refused.value.messages
        assert "already" in message and "_unique" not in message
