import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_home_page_loads(page: Page, live_server) -> None:
    response = page.goto(live_server.url)

    assert response is not None
    assert response.ok
    expect(page.get_by_test_id("example-trigger")).to_be_visible()


def test_htmx_partial_swaps_in_without_navigation(page: Page, live_server) -> None:
    page.goto(live_server.url)
    expect(page.get_by_test_id("example-result")).to_have_count(0)

    page.get_by_test_id("example-trigger").click()

    expect(page.get_by_test_id("example-result")).to_be_visible()
    assert page.url.rstrip("/") == live_server.url.rstrip("/")
