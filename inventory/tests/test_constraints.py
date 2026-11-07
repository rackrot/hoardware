"""Every DB constraint rejects bad rows: the backstop if a service skips a check."""

import pytest
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from inventory.models import Category, Location, PartType, StockItem
from inventory.tests.factories import (
    make_category,
    make_location,
    make_part,
    make_photo,
    make_stock,
)
from inventory.units import MAX_QUANTITY, MAX_TOTAL


@pytest.fixture
def part(db):
    return make_part()


def reject(fn):
    # The savepoint keeps the surrounding test transaction usable after the error.
    with pytest.raises(IntegrityError), transaction.atomic():
        fn()


def set_counters(part, **values):
    PartType.objects.filter(pk=part.pk).update(**values)


# Category / PartType


def test_category_name_unique_case_insensitive(db):
    make_category("Resistors")
    reject(lambda: Category.objects.create(name="resistors"))


def test_part_name_unique_per_category_case_insensitive(db):
    category = make_category()
    make_part(category, "M3 screw")
    reject(lambda: make_part(category, "m3 SCREW"))
    make_part(make_category(), "m3 screw")  # another category is fine


def test_on_hand_must_not_be_negative(part):
    reject(lambda: set_counters(part, on_hand=-1))


def test_reserved_must_not_be_negative(part):
    reject(lambda: set_counters(part, reserved=-1))


def test_reserved_must_not_exceed_on_hand(part):
    set_counters(part, on_hand=5, reserved=5)
    reject(lambda: set_counters(part, reserved=6))
    reject(lambda: set_counters(part, on_hand=4))
    part.refresh_from_db()
    assert (part.on_hand, part.reserved) == (5, 5)


def test_on_hand_above_max_total_rejected(part):
    set_counters(part, on_hand=MAX_TOTAL)
    reject(lambda: set_counters(part, on_hand=MAX_TOTAL + 1))


def test_on_hand_overflow_is_rejected_not_turned_into_float(part):
    """SQLite turns integer overflow past 2**63 into REAL; the CHECK must stop it first."""
    set_counters(part, on_hand=1)
    for _ in range(4):  # 4 * 2**62 passes 2**63
        try:
            with transaction.atomic():
                PartType.objects.filter(pk=part.pk).update(on_hand=F("on_hand") + 2**62)
        except IntegrityError:
            break
    else:
        pytest.fail("on_hand grew past 2**63 without being rejected")
    part.refresh_from_db()
    assert part.on_hand == 1
    assert isinstance(part.on_hand, int)


def test_min_stock_must_be_null_or_within_bounds(part):
    reject(lambda: set_counters(part, min_stock=-1))
    reject(lambda: set_counters(part, min_stock=MAX_QUANTITY + 1))
    for value in (0, MAX_QUANTITY, None):
        set_counters(part, min_stock=value)


def test_price_micros_must_be_null_or_within_bounds(part):
    reject(lambda: set_counters(part, price_micros=-1))
    reject(lambda: set_counters(part, price_micros=MAX_QUANTITY + 1))
    for value in (0, MAX_QUANTITY, None):
        set_counters(part, price_micros=value)


# StockItem


def test_stock_quantity_must_not_be_negative(part):
    reject(lambda: make_stock(part, quantity=-1))
    item = make_stock(part, quantity=0)
    reject(
        lambda: StockItem.objects.filter(pk=item.pk).update(quantity=F("quantity") - 1)
    )


def test_stock_quantity_above_max_rejected(part):
    make_stock(part, quantity=MAX_QUANTITY)
    reject(lambda: make_stock(part, quantity=MAX_QUANTITY + 1))


def test_stock_overflow_is_rejected_not_turned_into_float(part):
    item = make_stock(part, quantity=1)
    for _ in range(4):
        try:
            with transaction.atomic():
                StockItem.objects.filter(pk=item.pk).update(
                    quantity=F("quantity") + 2**62
                )
        except IntegrityError:
            break
    else:
        pytest.fail("quantity grew past 2**63 without being rejected")
    item.refresh_from_db()
    assert item.quantity == 1


def test_initial_quantity_must_be_null_or_within_bounds(part):
    reject(lambda: make_stock(part, initial_quantity=-1))
    reject(lambda: make_stock(part, initial_quantity=MAX_QUANTITY + 1))
    make_stock(part, initial_quantity=0, is_instance=True)
    make_stock(part, initial_quantity=MAX_QUANTITY, is_instance=True)
    make_stock(part, initial_quantity=None, is_instance=True)


def test_bulk_stock_is_one_lot_per_part_per_location(part):
    location = make_location()
    make_stock(part, location, 3)
    reject(lambda: make_stock(part, location, 4))
    make_stock(part, make_location(), 4)  # another location
    make_stock(make_part(), location, 4)  # another part


def test_instances_may_share_a_location(part):
    location = make_location()
    make_stock(part, location, 3, is_instance=True)
    make_stock(part, location, 3, is_instance=True)
    assert StockItem.objects.filter(part_type=part, location=location).count() == 2


def test_stock_requires_a_location(part):
    reject(lambda: StockItem.objects.create(part_type=part, location=None, quantity=1))


# Location


def test_sibling_location_names_are_unique(db):
    parent = make_location("Shelf")
    make_location("Box", parent)
    reject(lambda: make_location("Box", parent))
    make_location("Box", make_location("Other shelf"))


def test_root_location_names_are_unique(db):
    make_location("Garage")
    reject(lambda: make_location("Garage"))
    reject(lambda: Location.objects.create(name="Unsorted"))  # created by the migration


# PartPhoto


def test_two_live_primary_photos_on_one_part_rejected(part):
    make_photo(part, is_primary=True)
    reject(lambda: make_photo(part, is_primary=True))
    make_photo(part, is_primary=False)
    make_photo(make_part(), is_primary=True)  # another part is fine


def test_removed_primary_does_not_block_a_new_live_primary(part):
    make_photo(part, is_primary=True, removed_at=timezone.now())
    make_photo(part, is_primary=True)


def test_same_sha256_twice_on_a_part_rejected(part):
    make_photo(part, sha256="a" * 64)
    reject(lambda: make_photo(part, sha256="a" * 64))
    make_photo(make_part(), sha256="a" * 64)  # another part is fine


def test_removed_duplicate_sha256_is_allowed(part):
    make_photo(part, sha256="b" * 64, removed_at=timezone.now())
    make_photo(part, sha256="b" * 64)
    make_photo(part, sha256="b" * 64, removed_at=timezone.now())
