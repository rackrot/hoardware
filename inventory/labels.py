"""QR label helpers (PLAN S13): code validation, scan URLs, inline-SVG QR codes."""

import re

import segno
from django.conf import settings
from django.http import HttpRequest

from inventory.models import Location

# Prefix letter plus 8 base32 characters; the only shape the resolver and scanner accept.
CODE_RE = re.compile(r"[PLI][A-Z2-7]{8}")
SEPARATOR = " > "


def is_valid_code(code: str) -> bool:
    return CODE_RE.fullmatch(code) is not None


def qr_svg(url: str, code: str) -> str:
    # omitsize: emit a viewBox so the label's CSS size scales the code instead of cropping it.
    # border=0: the label supplies the 4 mm of white, so all 20 mm carry modules.
    svg = segno.make(url, error="m").svg_inline(omitsize=True, border=0)
    return svg.replace("<svg", f'<svg role="img" aria-label="QR code for {code}"', 1)


def scan_url(request: HttpRequest, code: str) -> str:
    base = settings.HOARDWARE_BASE_URL or request.build_absolute_uri("/")
    return f"{base.rstrip('/')}/s/{code}/"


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
