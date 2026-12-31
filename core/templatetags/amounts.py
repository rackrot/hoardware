import re

from django import template

from inventory import units

register = template.Library()

# A space between a number and its unit, inside "fl oz", or around the "x" of a size.
_GAP = re.compile(
    r"(?<=\d) (?=(?:pcs|pairs?|packs?|[µmck]?m|in|ft|yd|[mk]?g|oz|lb|m?L|fl oz|pt|qt|gal"
    r"|[mk]?[WVA]|m?Ah|[kM]?Ω|[pnµu]F|[kM]?Hz)\b)"
    r"|(?<=\d fl) (?=oz\b)"
    r"|(?<=\d) (?=[x×] ?\d)|(?<=\d[x×]) (?=\d)|(?<=\d [x×]) (?=\d)"
)


register.filter("unit_choices", units.unit_choices)


@register.filter
def nbsp_units(value: object) -> str:
    """Keep each amount or size on one line with its unit, in names and sentences shown
    to people. Never for stored data, CSV, MCP or form values."""
    return _GAP.sub("\xa0", str(value))
