import pytest
from playwright.sync_api import Page, expect

from accounts import tokens
from accounts.models import ApiToken

pytestmark = pytest.mark.e2e


def test_create_read_only_token_show_once_and_revoke(
    logged_in_page: Page, live_server, user
) -> None:
    page = logged_in_page
    tokens_url = f"{live_server.url}/accounts/tokens/"
    page.goto(tokens_url)

    form = page.get_by_test_id("token-form")
    form.locator("[name=name]").fill("ci-reader")
    form.locator("[name=read_only]").check()
    form.get_by_role("button").click()

    secret = page.get_by_test_id("new-token-secret").inner_text().strip()
    token = ApiToken.objects.get(user=user, name="ci-reader")
    assert token.read_only
    assert token.key_hash != secret  # only a hash is stored
    actor = tokens.verify(secret)
    assert actor is not None
    assert actor.read_only

    # A fresh visit never shows the secret again.
    page.goto(tokens_url)
    expect(page.get_by_test_id("new-token")).to_have_count(0)
    expect(page.get_by_test_id("token-list")).not_to_contain_text(secret)

    # Revoke it.
    row = (
        page.get_by_test_id("token-list")
        .get_by_role("row")
        .filter(has_text="ci-reader")
    )
    row.get_by_role("link").click()
    page.get_by_test_id("revoke-confirm").click()
    expect(row.get_by_role("link")).to_have_count(0)
    token.refresh_from_db()
    assert token.revoked_at is not None
    assert tokens.verify(secret) is None


def test_token_form_rejects_an_empty_name(logged_in_page: Page, live_server) -> None:
    page = logged_in_page
    page.goto(f"{live_server.url}/accounts/tokens/")
    page.get_by_test_id("token-form").get_by_role("button").click()

    expect(page.get_by_test_id("new-token")).to_have_count(0)
    assert not ApiToken.objects.exists()
