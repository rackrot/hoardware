import re

from django import template

register = template.Library()

# A space between a number and its unit, or around the "x" of a size.
_GAP = re.compile(
    r"(?<=\d) (?=(?:pcs|[µmck]?m|[mk]?g|[mk]?[WVA]|m?Ah|[kM]?Ω|[pnµu]F|[kM]?Hz)\b)"
    r"|(?<=\d) (?=[x×] ?\d)|(?<=\d[x×]) (?=\d)|(?<=\d [x×]) (?=\d)"
)


@register.filter
def nbsp_units(value: object) -> str:
    """Keep each amount or size on one line with its unit, in names and sentences shown
    to people. Never for stored data, CSV, MCP or form values."""
    return _GAP.sub("\xa0", str(value))
