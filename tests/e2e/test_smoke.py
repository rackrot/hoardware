import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_home_page_loads(logged_in_page: Page, live_server) -> None:
    response = logged_in_page.goto(live_server.url)

    assert response is not None
    assert response.ok
    expect(logged_in_page.get_by_test_id("empty-state")).to_be_visible()


def test_anonymous_visit_lands_on_login(page: Page, live_server) -> None:
    page.goto(live_server.url)

    expect(page.get_by_test_id("login-form")).to_be_visible()
