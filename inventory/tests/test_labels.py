import pytest
import segno
from django.urls import reverse

from inventory.labels import is_valid_code, qr_svg
from inventory.models import PartType
from inventory.services import stock
from inventory.tests.factories import make_location, make_part, make_stock

pytestmark = pytest.mark.django_db


def part_url(pk: int) -> str:
    return reverse("inventory:part_detail", args=[pk])


def test_resolver_redirects_by_prefix(client_logged_in) -> None:
    part = make_part()
    loc = make_location()
    item = make_stock(part, loc)

    r = client_logged_in.get(f"/s/{part.code}/")
    assert r.status_code == 302
    assert r["Location"] == part_url(part.pk)
    assert part_url(part.pk) == f"/catalog/parts/{part.pk}/"

    r = client_logged_in.get(f"/s/{loc.code}/")
    assert r["Location"] == reverse("inventory:location_detail", args=[loc.pk])

    r = client_logged_in.get(f"/s/{item.code}/")
    assert r["Location"].startswith(part_url(part.pk))
    assert str(item.pk) in r["Location"].split("#")[1]


def test_scanning_an_emptied_spool_shows_its_row(client_logged_in) -> None:
    part = make_part(tracked_individually=True)
    spool = stock.receive(part, make_location(), 5)
    stock.set_quantity(spool, 0)

    page = client_logged_in.get(f"/s/{spool.code}/", follow=True)

    assert f'id="stock-{spool.pk}"' in page.content.decode()


@pytest.mark.parametrize(
    "code",
    [
        "PAAAAAAAA",  # well formed, unknown
        "XAAAAAAAA",  # bad prefix
        "paaaaaaaa",  # lowercase
        "PAAAAAAA",  # short
        "PAAAAAAAAA",  # long
        "P1AAAAAAA",  # not base32
        "%2F%2Fevil.example",
        "https:%2F%2Fevil.example",
    ],
)
def test_bad_or_unknown_codes_404(client_logged_in, code) -> None:
    assert client_logged_in.get(f"/s/{code}/").status_code == 404


def test_resolver_never_redirects_off_site(client_logged_in) -> None:
    for probe in ("//evil.example", "/evil.example", "https://evil.example"):
        r = client_logged_in.get(f"/s/{probe}/")
        assert r.status_code == 404
    part = make_part()
    r = client_logged_in.get(f"/s/{part.code}/?next=https://evil.example")
    assert r["Location"] == part_url(part.pk)


def test_resolver_is_get_only(client_logged_in) -> None:
    part = make_part()
    assert client_logged_in.post(f"/s/{part.code}/").status_code == 405


def test_anonymous_redirected_to_login(client) -> None:
    part = make_part()
    for target in (f"/s/{part.code}/", "/labels/", "/scan/"):
        r = client.get(target)
        assert r.status_code == 302
        assert "/accounts/login/" in r["Location"]


def test_code_validation() -> None:
    assert is_valid_code("PABCDEF23")
    assert not is_valid_code("PABCDEF23\n")
    assert not is_valid_code("PABCDEF1")


def test_qr_svg_matches_segno() -> None:
    url = "http://testserver/s/PABCDEF23/"
    svg = qr_svg(url)
    assert svg.startswith("<svg")
    assert svg == segno.make(url, error="m").svg_inline(scale=4, omitsize=True)


def test_qr_svg_scales_to_the_printed_box() -> None:
    # Without a viewBox the CSS size on the label sheet crops a long URL's code.
    assert "viewBox=" in qr_svg("https://hoardware.homelab.monster/s/PABCDEF23/")


def test_sheet_encodes_scan_url_per_code(client_logged_in, settings) -> None:
    settings.HOARDWARE_BASE_URL = "https://inv.example/"
    loc = make_location()
    r = client_logged_in.get("/labels/", {"kind": "location", "ids": str(loc.pk)})
    assert r.status_code == 200
    body = r.content.decode()
    assert qr_svg(f"https://inv.example/s/{loc.code}/") in body
    assert loc.code in body


def test_sheet_falls_back_to_request_host(client_logged_in, settings) -> None:
    settings.HOARDWARE_BASE_URL = ""
    part = make_part()
    r = client_logged_in.get("/labels/", {"kind": "part", "ids": str(part.pk)})
    assert qr_svg(f"http://testserver/s/{part.code}/") in r.content.decode()


def test_sheet_caps_ids_and_ignores_missing(client_logged_in) -> None:
    parts = PartType.objects.bulk_create(
        [
            PartType(category=make_part().category, name=f"p{i}", unit="count")
            for i in range(205)
        ]
    )
    ids = ",".join(str(p.pk) for p in parts) + ",999999999,abc,-1," + "9" * 5000
    r = client_logged_in.get("/labels/", {"kind": "part", "ids": ids})
    assert r.status_code == 200
    assert r.content.decode().count('data-testid="label"') == 200

    r = client_logged_in.get("/labels/", {"kind": "part", "ids": "999999999,x"})
    assert r.status_code == 200
    assert 'data-testid="label"' not in r.content.decode()


def test_sheet_for_items_uses_item_codes(client_logged_in) -> None:
    part = make_part()
    item = make_stock(part, make_location())
    r = client_logged_in.get("/labels/", {"kind": "item", "ids": [item.pk]})
    assert f'data-code="{item.code}"' in r.content.decode()


def test_picker_and_unknown_kind(client_logged_in) -> None:
    loc = make_location()
    r = client_logged_in.get("/labels/", {"kind": "location"})
    assert f'value="{loc.pk}"' in r.content.decode()
    assert client_logged_in.get("/labels/", {"kind": "bogus"}).status_code == 200
    assert client_logged_in.get("/labels/").status_code == 200


def test_scan_page_renders(client_logged_in) -> None:
    assert client_logged_in.get("/scan/").status_code == 200


def test_picker_notes_truncation(client_logged_in) -> None:
    category = make_part().category
    PartType.objects.bulk_create(
        [PartType(category=category, name=f"q{i}", unit="count") for i in range(201)]
    )
    r = client_logged_in.get("/labels/", {"kind": "part"})
    assert r.content.decode().count('name="ids"') == 200
    assert 'data-testid="picker-truncated"' in r.content.decode()


def test_scan_code_param_redirects_only_to_resolver(client_logged_in) -> None:
    part = make_part()
    r = client_logged_in.get("/scan/", {"code": f" {part.code.lower()} "})
    assert r.status_code == 302
    assert r["Location"] == f"/s/{part.code}/"


@pytest.mark.parametrize(
    "code", ["", "nope", "https://evil.example/", "//evil.example"]
)
def test_scan_code_param_rejects_invalid(client_logged_in, code) -> None:
    r = client_logged_in.get("/scan/", {"code": code})
    assert r.status_code == 200
