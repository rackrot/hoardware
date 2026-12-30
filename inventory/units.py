"""Integer base units for quantities (PLAN 2.3).

Grams are stored as milligrams and meters as millimeters, so SUM() and the
CHECK constraints stay exact on SQLite. Floats never enter this module.
"""

from decimal import Decimal, InvalidOperation

SCALE = {"count": 1, "g": 1000, "m": 1000}
# What people read; "count" is what is stored.
UNIT_LABELS = {"count": "pcs", "g": "g", "m": "m"}

# Largest single quantity (one StockItem) and largest per-part total, in base units.
# SQLite turns integer overflow past 2**63 into REAL, so the PartType.on_hand CHECK
# against MAX_TOTAL keeps the cached counters exact integers.
MAX_QUANTITY = 10**15
MAX_TOTAL = 10**17

_MAX_DIGITS = len(str(MAX_QUANTITY))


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
            raise ValueError(
                f"quantity exceeds the maximum of {MAX_QUANTITY} base units"
            )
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
        raise ValueError(f"quantity exceeds the maximum of {MAX_QUANTITY} base units")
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
