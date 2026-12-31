"""Integer base units for quantities (PLAN 2.3).

A quantity is stored as an integer in its part's own unit times that unit's scale (grams
as thousandths, fluid ounces as millionths), so SUM() and the CHECK constraints stay
exact on SQLite. Floats never enter this module.
"""

import math
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import NamedTuple


class UnitSpec(NamedTuple):
    label: str  # what people read after an amount
    scale: int  # base units per unit; a power of ten, fixed once stored
    step: str  # one tap on the part page, in this unit
    factor: str = "1"  # its size in mm, g or mL, to convert within a kind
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
        "cm": UnitSpec("cm", _MILLIONTHS, "1", "10"),
        "m": UnitSpec("m", 1000, "1", "1000"),
        "in": UnitSpec("in", _MILLIONTHS, "1", "25.4"),
        "ft": UnitSpec("ft", _MILLIONTHS, "1", "304.8"),
        "yd": UnitSpec("yd", _MILLIONTHS, "1", "914.4"),
    },
    "Weight": {
        "mg": UnitSpec("mg", _MILLIONTHS, "100", "0.001"),
        "g": UnitSpec("g", 1000, "10"),
        "kg": UnitSpec("kg", _MILLIONTHS, "0.1", "1000"),
        "oz": UnitSpec("oz", _MILLIONTHS, "1", "28.349523125"),
        "lb": UnitSpec("lb", _MILLIONTHS, "0.1", "453.59237"),
    },
    "Volume": {
        "ml": UnitSpec("mL", _MILLIONTHS, "10"),
        "l": UnitSpec("L", _MILLIONTHS, "0.1", "1000"),
        "fl_oz": UnitSpec("fl oz", _MILLIONTHS, "1", "29.5735295625", "fl oz (US)"),
        "pt": UnitSpec("pt", _MILLIONTHS, "0.1", "473.176473", "pint"),
        "qt": UnitSpec("qt", _MILLIONTHS, "0.1", "946.352946", "quart"),
        "gal": UnitSpec("gal", _MILLIONTHS, "0.1", "3785.411784", "gallon (US)"),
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


def unit_options(unit: str) -> list[tuple[str, str]]:
    """(code, label) of the units an amount of a part in `unit` may be typed in; empty
    where there is nothing to choose. Each count is a kind of its own."""
    for kind, units in UNIT_GROUPS.items():
        if unit in units and kind != "Count":
            return [(code, spec.label) for code, spec in units.items()]
    return []


def unit_choices(unit: str | None, chosen: str | None) -> list[tuple[str, str]]:
    """`unit_options`, plus a `chosen` unit the part cannot take: it stays visible and
    saving is refused, so an amount typed in it is never read in another unit."""
    options = unit_options(unit)
    stale = chosen in UNITS and chosen != unit and chosen not in dict(options)
    if unit in UNITS and stale:
        options = options or [(unit, UNIT_LABELS[unit])]
        return [*options, (chosen, UNIT_LABELS[chosen])]
    return options


# An amount with its unit, as CSV and MCP write it: "6 in", "1.5 fl oz".
_SUFFIXED = re.compile(r"(.*?[\d.])\s*([a-z_][a-z_ ()]*)", re.IGNORECASE)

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


def base_ratio(old: str, new: str) -> Fraction:
    """Base units of `new` in one base unit of `old`, a unit of the same kind."""
    ratio = Fraction(UNITS[old].factor) / Fraction(UNITS[new].factor)
    return ratio * SCALE[new] / SCALE[old]


def convert_price(micros: int, old: str, new: str) -> int:
    """A price per one `old` as the price per one `new`, rounded half up."""
    return _half_up(micros * Fraction(UNITS[new].factor) / Fraction(UNITS[old].factor))


def split_suffix(text: str) -> tuple[str, str | None]:
    """An amount's number and the unit its text ends with, if it names one."""
    match = _SUFFIXED.fullmatch(text.strip())
    if match and (unit := UNIT_ALIASES.get(match[2].lower())):
        return match[1], unit
    return text, None


def _half_up(value: Fraction) -> int:
    """A non-negative fraction rounded to the nearest integer."""
    return int(value + Fraction(1, 2))


def _convert(number: Decimal, typed: str, unit: str, current: int | None) -> int:
    """A non-zero amount of `typed` as base units of `unit`, without a sign."""
    # Exponents this far out would build enormous integers.
    if number.adjusted() > _MAX_DIGITS:
        raise _too_large(unit)
    base = 0
    if number.adjusted() > -_MAX_DIGITS:
        amount = Fraction(number.copy_abs())
        ratio = Fraction(UNITS[typed].factor) / Fraction(UNITS[unit].factor)
        exact = amount * ratio * SCALE[unit]
        base = _half_up(exact)
        if current:
            # The stored amount as it reads in the typed unit means exactly that amount,
            # and so does one a unit change rounded up to it.
            shown = _half_up(Fraction(current, SCALE[unit]) / ratio * SCALE[typed])
            if amount == Fraction(shown, SCALE[typed]) or math.ceil(exact) == current:
                base = current
    if not base:
        raise ValueError(f"too small: rounds to 0 {UNIT_LABELS[unit]}")
    return base


def parse_quantity(
    value: str | Decimal | int,
    unit: str,
    *,
    allow_negative: bool = False,
    typed_unit: str | None = None,
    current: int | None = None,
) -> int:
    """Convert a display value ("1.5" grams) to integer base units (1500).

    The value is in `typed_unit`, or in the unit its text ends with (which wins), and
    otherwise in `unit`. Another unit of the same kind is converted, rounding half up.
    `current` is the amount the value may mean in full: what to set, or the most there
    is to take away. A positive signed value is an addition and never means it.

    Raises ValueError for floats, bools, malformed or non-finite text, negatives
    (unless allow_negative), more fractional digits than the unit's scale allows
    (unconverted values only), units of another kind, non-zero amounts that convert to
    zero, and magnitudes above MAX_QUANTITY.
    """
    if unit not in SCALE:
        raise ValueError(f"unknown unit: {unit!r}")
    if isinstance(value, bool) or not isinstance(value, str | Decimal | int):
        raise ValueError(
            f"quantity must be a string, Decimal or int, not {type(value).__name__}"
        )
    if isinstance(value, str):
        value, suffix = split_suffix(value)
        typed_unit = suffix or typed_unit
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"not a number: {value!r}") from None
    if not number.is_finite():
        raise ValueError(f"not a finite number: {value!r}")

    if typed_unit and typed_unit != unit:
        if typed_unit not in dict(unit_options(unit)):
            typed_label = UNIT_LABELS.get(typed_unit, typed_unit)
            raise ValueError(
                f"{typed_label} cannot be converted to {UNIT_LABELS[unit]}"
            )
        if not number:
            return 0
        if number < 0 and not allow_negative:
            raise ValueError("quantity must not be negative")
        if allow_negative and number > 0:
            current = None
        base = _convert(number, typed_unit, unit, current)
        if base > MAX_QUANTITY:
            raise _too_large(unit)
        return -base if number < 0 else base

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
