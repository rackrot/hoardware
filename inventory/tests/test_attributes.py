from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from inventory.attributes import validate
from inventory.models import AttributeDefinition
from inventory.tests.factories import make_category

T = AttributeDefinition.Type


def define(category, key, type_, **kwargs):
    return AttributeDefinition.objects.create(
        category=category, key=key, label=key, type=type_, **kwargs
    )


@pytest.fixture
def category(db):
    category = make_category()
    define(category, "note", T.TEXT)
    define(category, "pins", T.INTEGER)
    define(category, "ohms", T.DECIMAL)
    define(category, "thread", T.CHOICE, choices=["M3", "M4"])
    define(category, "shielded", T.BOOL)
    return category


def errors(category, raw):
    with pytest.raises(ValidationError) as excinfo:
        validate(category, raw)
    return excinfo.value.message_dict


def test_valid_values_are_coerced_to_stored_form(category):
    cleaned = validate(
        category,
        {
            "note": "  hello ",
            "pins": "8",
            "ohms": Decimal("4.70"),
            "thread": "M3",
            "shielded": "Yes",
        },
    )
    assert cleaned == {
        "note": "hello",
        "pins": 8,
        "ohms": "4.70",
        "thread": "M3",
        "shielded": True,
    }
    assert isinstance(cleaned["pins"], int)
    assert isinstance(cleaned["ohms"], str)


@pytest.mark.parametrize(
    "value",
    [
        "1e100000000",
        "1e999999999",
        "1e-999999999",
        "1e31",
        "NaN",
        "Infinity",
        "-Infinity",
        "1" * 31,
    ],
)
def test_decimal_with_huge_exponent_or_digits_is_rejected(category, value):
    assert set(errors(category, {"ohms": value})) == {"ohms"}
    assert set(errors(category, {"ohms": Decimal(value)})) == {"ohms"}


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("4.70", "4.70"),
        ("-0.001", "-0.001"),
        ("1e3", "1000"),
        ("1e-3", "0.001"),
        ("1" * 30, "1" * 30),
    ],
)
def test_normal_decimal_still_works(category, value, stored):
    assert validate(category, {"ohms": value}) == {"ohms": stored}


def test_native_json_types_pass(category):
    cleaned = validate(category, {"pins": 8, "ohms": 10, "shielded": False})
    assert cleaned == {"pins": 8, "ohms": "10", "shielded": False}


def test_blank_and_none_are_omitted(category):
    assert validate(category, {"note": "", "pins": None, "ohms": "  "}) == {}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("note", 5),
        ("pins", "8.5"),
        ("pins", 8.0),
        ("pins", True),
        ("pins", "x"),
        ("ohms", 4.7),
        ("ohms", "abc"),
        ("ohms", "NaN"),
        ("thread", "M5"),
        ("thread", 3),
        ("shielded", "maybe"),
        ("shielded", 1),
    ],
)
def test_invalid_value_is_rejected_per_key(category, key, value):
    assert set(errors(category, {key: value})) == {key}


def test_unknown_key_is_rejected(category):
    assert set(errors(category, {"colour": "red"})) == {"colour"}


def test_required_is_enforced(category):
    define(category, "voltage", T.INTEGER, required=True)
    assert set(errors(category, {})) == {"voltage"}
    assert set(errors(category, {"voltage": ""})) == {"voltage"}
    assert validate(category, {"voltage": "5"}) == {"voltage": 5}


def test_all_errors_are_reported_together(category):
    assert set(errors(category, {"pins": "x", "colour": "red"})) == {"pins", "colour"}


def test_definitions_of_other_categories_do_not_apply(category):
    other = make_category()
    assert set(errors(other, {"pins": "8"})) == {"pins"}
