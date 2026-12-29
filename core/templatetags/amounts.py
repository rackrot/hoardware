import re

from django import template

register = template.Library()

_GAP = re.compile(r"(?<=\d) (?=(?:pcs|g|m)\b)")


@register.filter
def nbsp_units(value: object) -> str:
    """Keep each amount on one line with its unit, in a sentence built on the server."""
    return _GAP.sub("\xa0", str(value))
