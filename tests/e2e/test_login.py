import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_login_through_the_ui(page: Page, live_server, user) -> None:
    page.goto(f"{live_server.url}/catalog/")
    form = page.get_by_test_id("login-form")
    expect(form).to_be_visible()  # anonymous visitors are sent to log in

    form.locator("[name=username]").fill(user.username)
    form.locator("[name=password]").fill("pw")
    page.get_by_test_id("login-submit").click()

    expect(page.get_by_test_id("login-form")).to_have_count(0)
    expect(page.get_by_test_id("part-results")).to_be_visible()  # back on /catalog/


def test_wrong_password_stays_on_login(page: Page, live_server, user) -> None:
    page.goto(f"{live_server.url}/accounts/login/")
    form = page.get_by_test_id("login-form")
    form.locator("[name=username]").fill(user.username)
    form.locator("[name=password]").fill("wrong")
    page.get_by_test_id("login-submit").click()

    expect(page.get_by_test_id("login-form")).to_be_visible()
    expect(page.get_by_test_id("nav-logout")).to_have_count(0)
