import re

import pytest

pytestmark = pytest.mark.django_db

DESTINATIONS = [
    "/",
    "/catalog/",
    "/scan/",
    "/projects/",
    "/tools/",
    "/locations/",
    "/shopping/",
    "/labels/",
    "/data/",
    "/audit/",
    "/accounts/tokens/",
]


def test_every_destination_is_in_the_side_menu_and_the_phone_bar(client_logged_in):
    # A page below a section, so the current-page marking has to follow the prefix.
    html = client_logged_in.get("/catalog/categories/").content.decode()

    for label in ("Main", "Main, phone"):
        nav = re.search(rf'<nav[^>]*aria-label="{label}".*?</nav>', html, re.S)
        assert nav, f"no {label!r} navigation"
        assert re.findall(r'<a [^>]*href="([^"]*)"', nav[0]) == DESTINATIONS
        assert 'action="/accounts/logout/"' in nav[0]
        current = re.findall(r'<a [^>]*href="([^"]*)"[^>]*aria-current="page"', nav[0])
        assert current == ["/catalog/"]
