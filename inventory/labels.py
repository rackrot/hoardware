"""QR label helpers (PLAN S13): code validation, scan URLs, inline-SVG QR codes."""

import re
from collections import Counter
from collections.abc import Iterable

import segno
from django.conf import settings
from django.http import HttpRequest

from inventory.models import Location, PartType, StockItem

# Prefix letter plus 8 base32 characters; the only shape the resolver and scanner accept.
CODE_RE = re.compile(r"[PLI][A-Z2-7]{8}")
SEPARATOR = " > "


def is_valid_code(code: str) -> bool:
    return CODE_RE.fullmatch(code) is not None


def find_by_code(code: str) -> PartType | Location | StockItem | None:
    """The row a valid label code points to; the prefix letter says which kind."""
    model = {"P": PartType, "L": Location}.get(code[0], StockItem)
    return model.objects.filter(code=code).first()


def qr_svg(url: str, code: str) -> str:
    # omitsize: emit a viewBox so the label's CSS size scales the code instead of cropping it.
    # border=0: the label supplies the 4 mm of white, so all 20 mm carry modules.
    svg = segno.make(url, error="m").svg_inline(omitsize=True, border=0)
    return svg.replace("<svg", f'<svg role="img" aria-label="QR code for {code}"', 1)


def scan_url(request: HttpRequest, code: str) -> str:
    base = settings.HOARDWARE_BASE_URL or request.build_absolute_uri("/")
    return f"{base.rstrip('/')}/s/{code}/"


def unit_codes(items: Iterable[StockItem]) -> dict[int, str]:
    """The stock codes of the rows that share a location and label, which only the code
    on their printed labels tells apart."""
    items = list(items)
    seen = Counter((i.location_id, i.label) for i in items)
    return {i.pk: i.code for i in items if seen[i.location_id, i.label] > 1}


def unit_names(items: Iterable[StockItem], paths: dict[int, str]) -> dict[int, str]:
    """Stock item id to its name among `items`: location path, label and, if another
    would read the same, its code."""
    items = list(items)
    codes = unit_codes(items)
    return {
        # `paths` may predate a bin that has been added since.
        i.pk: paths.get(i.location_id, i.location.name)
        + (f" ({i.label})" if i.label else "")
        + (f" [{codes[i.pk]}]" if i.pk in codes else "")
        for i in items
    }


def location_paths(locations: list[Location]) -> dict[int, str]:
    """Full name path ("Shop > Shelf 2") for each given location, in one query."""
    wanted = {int(i) for loc in locations for i in loc.path.strip("/").split("/") if i}
    names = Location.objects.in_bulk(wanted)
    return {
        loc.pk: SEPARATOR.join(
            names[int(i)].name
            for i in loc.path.strip("/").split("/")
            if int(i) in names
        )
        for loc in locations
    }
