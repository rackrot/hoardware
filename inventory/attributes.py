"""Validation of per-category part attributes (PLAN 2.3).

One function shared by forms, CSV import and MCP so all three agree.
Decimal values are stored as strings, never floats.
"""

from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError

from .models import AttributeDefinition, Category

_TRUE = {"true", "1", "yes", "y"}
_FALSE = {"false", "0", "no", "n"}
_MAX_DECIMAL_MAGNITUDE = 30  # decimal exponent bound (about 1e30)
_MAX_DECIMAL_DIGITS = 30


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _coerce(definition: AttributeDefinition, value: object) -> object:
    """Return the stored form of value or raise ValueError with a user-facing reason."""
    kind = definition.type
    if kind == AttributeDefinition.Type.TEXT:
        if not isinstance(value, str):
            raise ValueError("must be text")
        return value.strip()
    if kind == AttributeDefinition.Type.INTEGER:
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError("must be a whole number")
        try:
            return int(value.strip() if isinstance(value, str) else value)
        except ValueError:
            raise ValueError("must be a whole number") from None
    if kind == AttributeDefinition.Type.DECIMAL:
        if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
            raise ValueError("must be a decimal number")
        try:
            number = (
                value if isinstance(value, Decimal) else Decimal(str(value).strip())
            )
        except InvalidOperation:
            raise ValueError("must be a decimal number") from None
        if not number.is_finite():
            raise ValueError("must be a decimal number")
        # Bound size before format(): "1e999999999" would expand to a gigabyte string.
        if (
            abs(number.adjusted()) > _MAX_DECIMAL_MAGNITUDE
            or len(number.as_tuple().digits) > _MAX_DECIMAL_DIGITS
        ):
            raise ValueError("number is too large or too precise")
        return format(number, "f")
    if kind == AttributeDefinition.Type.CHOICE:
        if not isinstance(value, str) or value.strip() not in definition.choices:
            raise ValueError("must be one of the defined choices")
        return value.strip()
    if kind == AttributeDefinition.Type.BOOL:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            return value.strip().lower() in _TRUE
        raise ValueError("must be true or false")
    raise ValueError(f"unsupported attribute type {kind!r}")


def is_stored_form(definition: AttributeDefinition, value: object) -> bool:
    """Whether a stored value is what saving it under `definition` would store."""
    try:
        return _coerce(definition, value) == value
    except ValueError:
        return False


def validate(category: Category, raw: dict, *, require: bool = True) -> dict:
    """Validate raw against the category's definitions and return the cleaned dict.

    Unknown keys are rejected, required keys enforced, values coerced to their
    type. Blank values are treated as absent and omitted. Raises ValidationError
    keyed by attribute key. `require=False` leaves required keys to the caller.
    """
    definitions = {d.key: d for d in category.attribute_definitions.all()}
    errors: dict[str, str] = {
        key: "unknown attribute" for key in raw if key not in definitions
    }
    cleaned: dict[str, object] = {}
    for key, definition in definitions.items():
        value = raw.get(key)
        if _is_blank(value):
            if require and definition.required:
                errors[key] = "required"
            continue
        try:
            cleaned[key] = _coerce(definition, value)
        except ValueError as exc:
            errors[key] = str(exc)
    if errors:
        raise ValidationError(errors)
    return cleaned
