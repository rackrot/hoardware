import pytest
from playwright.sync_api import Page, expect

from inventory.tests.factories import make_part
from projects.tests.helpers import planned, stocked

pytestmark = pytest.mark.e2e

PAGES = [
    "/",
    "/catalog/",
    "/catalog/categories/",
    "/locations/",
    "/projects/",
    "/tools/",
    "/shopping/",
    "/labels/",
    "/scan/",
    "/data/",
    "/audit/",
    "/accounts/tokens/",
]


@pytest.fixture
def detail_paths() -> list[str]:
    part = stocked(5, name="Smoke part")
    project = planned((part, 2), name="Smoke project")
    return [f"/catalog/parts/{part.pk}/", f"/projects/{project.pk}/"]


@pytest.mark.parametrize("path", PAGES)
def test_page_has_no_console_errors_and_takes_keyboard_focus(
    logged_in_page: Page, live_server, console_errors, path
) -> None:
    _check_page(logged_in_page, live_server, console_errors, path)


def test_detail_pages_have_no_console_errors_and_take_keyboard_focus(
    logged_in_page: Page, live_server, console_errors, detail_paths
) -> None:
    for path in detail_paths:
        _check_page(logged_in_page, live_server, console_errors, path)


def _check_page(page: Page, live_server, console_errors, path: str) -> None:
    page.goto(f"{live_server.url}{path}")
    page.wait_for_load_state("networkidle")

    page.keyboard.press("Tab")

    focused = page.evaluate("document.activeElement?.tagName")
    assert focused not in (None, "BODY", "HTML")
    assert console_errors == []


def test_mobile_viewport_smoke(
    browser, live_server, client_logged_in, settings
) -> None:
    context = browser.new_context(viewport={"width": 390, "height": 844})
    cookie = client_logged_in.cookies[settings.SESSION_COOKIE_NAME].value
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": cookie,
                "url": live_server.url,
            }
        ]
    )
    page = context.new_page()
    try:
        make_part(name="Card part")

        page.goto(live_server.url)
        page.get_by_test_id("tab-catalog").click()
        expect(page.get_by_test_id("part-row")).to_have_count(1)
        # On a phone each row is a card, not a table row.
        display = page.get_by_test_id("part-row").evaluate(
            "el => getComputedStyle(el).display"
        )
        assert display != "table-row"
        # The cards' `display` must not take the cells out of the accessibility tree.
        # get_by_role reads the DOM; the CDP tree is what the browser itself exposes.
        expect(page.get_by_test_id("part-row").get_by_role("cell")).to_have_count(4)
        tree = context.new_cdp_session(page).send("Accessibility.getFullAXTree")
        roles = [n["role"]["value"] for n in tree["nodes"] if not n["ignored"]]
        assert roles.count("cell") == 4

        page.get_by_test_id("tab-scan").click()
        expect(page.get_by_test_id("manual-form")).to_be_visible()
    finally:
        context.close()
