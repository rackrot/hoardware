"""Integer base units for quantities (PLAN 2.3).

A quantity is stored as an integer in its part's own unit times that unit's scale (grams
as thousandths, fluid ounces as millionths), so SUM() and the CHECK constraints stay
exact on SQLite. Floats never enter this module.
"""

from decimal import Decimal, InvalidOperation
from typing import NamedTuple


class UnitSpec(NamedTuple):
    label: str  # what people read after an amount
    scale: int  # base units per unit; a power of ten, fixed once stored
    step: str  # one tap on the part page, in this unit
    name: str = ""  # in the unit dropdown, where it differs from the label


_MILLIONTHS = 10**6

# Dropdown group -> stored code -> unit.
UNIT_GROUPS = {
    "Count": {
        "count": UnitSpec("pcs", 1, "1"),
        "pair": UnitSpec("pair", 1, "1"),
        "pack": UnitSpec("pack", 1, "1"),
    },
    "Length": {
        "mm": UnitSpec("mm", _MILLIONTHS, "10"),
        "cm": UnitSpec("cm", _MILLIONTHS, "1"),
        "m": UnitSpec("m", 1000, "1"),
        "in": UnitSpec("in", _MILLIONTHS, "1"),
        "ft": UnitSpec("ft", _MILLIONTHS, "1"),
        "yd": UnitSpec("yd", _MILLIONTHS, "1"),
    },
    "Weight": {
        "mg": UnitSpec("mg", _MILLIONTHS, "100"),
        "g": UnitSpec("g", 1000, "10"),
        "kg": UnitSpec("kg", _MILLIONTHS, "0.1"),
        "oz": UnitSpec("oz", _MILLIONTHS, "1"),
        "lb": UnitSpec("lb", _MILLIONTHS, "0.1"),
    },
    "Volume": {
        "ml": UnitSpec("mL", _MILLIONTHS, "10"),
        "l": UnitSpec("L", _MILLIONTHS, "0.1"),
        "fl_oz": UnitSpec("fl oz", _MILLIONTHS, "1", "fl oz (US)"),
        "pt": UnitSpec("pt", _MILLIONTHS, "0.1", "pint"),
        "qt": UnitSpec("qt", _MILLIONTHS, "0.1", "quart"),
        "gal": UnitSpec("gal", _MILLIONTHS, "0.1", "gallon (US)"),
    },
}
UNITS = {code: unit for group in UNIT_GROUPS.values() for code, unit in group.items()}
SCALE = {code: unit.scale for code, unit in UNITS.items()}
UNIT_LABELS = {code: unit.label for code, unit in UNITS.items()}
UNIT_CHOICES = [
    (group, [(code, unit.name or unit.label) for code, unit in units.items()])
    for group, units in UNIT_GROUPS.items()
]
# Lower-cased code, label or dropdown name -> code, for reading CSV files.
UNIT_ALIASES = {
    text.lower(): code
    for code, unit in UNITS.items()
    for text in (code, unit.label, unit.name or unit.label)
}

# Largest single quantity (one StockItem) and largest per-part total, in base units.
# SQLite turns integer overflow past 2**63 into REAL, so the PartType.on_hand CHECK
# against MAX_TOTAL keeps the cached counters exact integers.
MAX_QUANTITY = 10**15
MAX_TOTAL = 10**17

_MAX_DIGITS = len(str(MAX_QUANTITY))


def _too_large(unit: str) -> ValueError:
    return ValueError(
        f"quantity exceeds the maximum of {format_amount(MAX_QUANTITY, unit)}"
    )


def parse_quantity(
    value: str | Decimal | int, unit: str, *, allow_negative: bool = False
) -> int:
    """Convert a display value ("1.5" grams) to integer base units (1500).

    Raises ValueError for floats, bools, malformed or non-finite text, negatives
    (unless allow_negative), more fractional digits than the unit's scale allows,
    and magnitudes above MAX_QUANTITY.
    """
    if unit not in SCALE:
        raise ValueError(f"unknown unit: {unit!r}")
    if isinstance(value, bool) or not isinstance(value, str | Decimal | int):
        raise ValueError(
            f"quantity must be a string, Decimal or int, not {type(value).__name__}"
        )
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"not a number: {value!r}") from None
    if not number.is_finite():
        raise ValueError(f"not a finite number: {value!r}")

    # Pure integer arithmetic from the Decimal tuple: no context rounding can hide digits.
    sign, digits, exponent = number.as_tuple()
    coefficient = int("".join(map(str, digits)))
    if coefficient == 0:
        return 0
    if sign and not allow_negative:
        raise ValueError("quantity must not be negative")

    shift = exponent + len(str(SCALE[unit])) - 1  # SCALE values are powers of ten
    if shift >= 0:
        if len(digits) + shift > _MAX_DIGITS:
            raise _too_large(unit)
        base = coefficient * 10**shift
    else:
        if -shift > len(
            digits
        ):  # nonzero coefficient cannot divide evenly; avoids a huge power
            raise ValueError(f"too many decimal places for unit {unit!r}")
        base, remainder = divmod(coefficient, 10**-shift)
        if remainder:
            raise ValueError(f"too many decimal places for unit {unit!r}")
    if base > MAX_QUANTITY:
        raise _too_large(unit)
    return -base if sign else base


def format_quantity(base: int, unit: str) -> str:
    """Convert integer base units to a display string with trailing zeros trimmed."""
    scale = SCALE[unit]
    sign = "-" if base < 0 else ""
    whole, fraction = divmod(abs(base), scale)
    if not fraction:
        return f"{sign}{whole}"
    width = len(str(scale)) - 1
    return f"{sign}{whole}.{str(fraction).zfill(width).rstrip('0')}"


def format_amount(base: int, unit: str) -> str:
    """`format_quantity` with the unit label, for text people read."""
    return f"{format_quantity(base, unit)} {UNIT_LABELS[unit]}"
