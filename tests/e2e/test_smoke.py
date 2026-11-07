import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_home_page_loads(logged_in_page: Page, live_server) -> None:
    response = logged_in_page.goto(live_server.url)

    assert response is not None
    assert response.ok
    expect(logged_in_page.get_by_test_id("example-trigger")).to_be_visible()


def test_htmx_partial_swaps_in_without_navigation(
    logged_in_page: Page, live_server
) -> None:
    logged_in_page.goto(live_server.url)
    expect(logged_in_page.get_by_test_id("example-result")).to_have_count(0)

    logged_in_page.get_by_test_id("example-trigger").click()

    expect(logged_in_page.get_by_test_id("example-result")).to_be_visible()
    assert logged_in_page.url.rstrip("/") == live_server.url.rstrip("/")


def test_anonymous_visit_lands_on_login(page: Page, live_server) -> None:
    page.goto(live_server.url)

    expect(page.get_by_test_id("login-form")).to_be_visible()
