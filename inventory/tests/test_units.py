from decimal import Decimal

import pytest

from inventory.units import (
    MAX_QUANTITY,
    format_amount,
    format_quantity,
    parse_quantity,
)


@pytest.mark.parametrize(
    ("text", "unit", "expected"),
    [
        ("1.5", "g", 1500),
        ("0.001", "g", 1),
        ("2", "m", 2000),
        ("0.5", "m", 500),
        ("7", "count", 7),
        (" 3 ", "count", 3),
        ("1e1", "count", 10),
        (Decimal("2.25"), "g", 2250),
        (4, "g", 4000),
        ("0", "g", 0),
    ],
)
def test_parse_quantity(text, unit, expected):
    assert parse_quantity(text, unit) == expected


@pytest.mark.parametrize(
    ("value", "unit"),
    [
        ("0.0001", "m"),
        ("0.0001", "g"),
        ("1.5", "count"),
        ("1e-1000000", "g"),
        (1.5, "g"),
        (1.0, "count"),
        (True, "count"),
        (None, "count"),
        ("abc", "g"),
        ("", "g"),
        ("NaN", "g"),
        ("Infinity", "g"),
        ("-1", "count"),
        ("-0.5", "g"),
        (MAX_QUANTITY + 1, "count"),
        ("1000000000000.001", "g"),
        ("1e30", "count"),
        ("1e999999999", "count"),
        ("1", "parsec"),
    ],
)
def test_parse_quantity_rejects(value, unit):
    with pytest.raises(ValueError):  # noqa: PT011
        parse_quantity(value, unit)


def test_parse_quantity_accepts_max_and_rejects_just_above():
    assert parse_quantity(MAX_QUANTITY, "count") == MAX_QUANTITY
    assert parse_quantity("1000000000000", "g") == MAX_QUANTITY
    with pytest.raises(ValueError):  # noqa: PT011
        parse_quantity("1000000000000.001", "g")


def test_stored_gram_and_metre_amounts_read_as_before():
    """Rows written before the other units were added are thousandths, unmigrated."""
    assert format_amount(750_000, "g") == "750 g"
    assert format_amount(12_500, "m") == "12.5 m"


def test_over_the_maximum_is_refused_in_the_units_own_figures():
    with pytest.raises(ValueError, match="maximum of 1000000000 fl oz$"):
        parse_quantity("1000000000.000001", "fl_oz")


def test_parse_quantity_negative_only_when_allowed():
    assert parse_quantity("-1.5", "g", allow_negative=True) == -1500
    with pytest.raises(ValueError):  # noqa: PT011
        parse_quantity("-1.5", "g")


@pytest.mark.parametrize(
    ("base", "unit", "text"),
    [
        (1500, "g", "1.5"),
        (2000, "g", "2"),
        (1, "g", "0.001"),
        (50, "m", "0.05"),
        (0, "m", "0"),
        (7, "count", "7"),
        (-1500, "g", "-1.5"),
    ],
)
def test_format_quantity(base, unit, text):
    assert format_quantity(base, unit) == text


@pytest.mark.parametrize("unit", ["count", "g", "m"])
@pytest.mark.parametrize("base", [0, 1, 7, 999, 1000, 1001, 123456789, MAX_QUANTITY])
def test_round_trip(unit, base):
    assert parse_quantity(format_quantity(base, unit), unit) == base


@pytest.mark.parametrize(
    "value, unit, message",
    [
        ("0.001 mm", "m", "rounds to 0"),  # not a silent zero
        ("1 g", "ft", "cannot be converted"),
        ("1 pair", "count", "cannot be converted"),
    ],
)
def test_parse_quantity_refuses_a_conversion(value, unit, message):
    with pytest.raises(ValueError, match=message):
        parse_quantity(value, unit)


def test_zero_in_another_kind_of_unit_is_refused():
    with pytest.raises(ValueError, match="cannot be converted"):
        parse_quantity("0 g", "ft")
