"""A shopping tick on a slow connection."""

import pytest
from playwright.sync_api import Page, expect

from inventory.tests.factories import make_part
from projects.tests.helpers import planned
from shopping.models import ShoppingTick

pytestmark = pytest.mark.e2e


def test_untick_while_the_tick_is_still_saving_is_kept(
    logged_in_page: Page, live_server
) -> None:
    page = logged_in_page
    part = make_part(name="Washer")
    planned((part, 2))
    held = []
    page.route("**/shopping/tick/*/", held.append)
    page.goto(f"{live_server.url}/shopping/")
    box = page.locator(f"#tick-{part.pk}")

    def saving(number: int):
        """The nth tick request, held until it is let through."""
        for _ in range(100):
            if len(held) >= number:
                return held[number - 1]
            page.wait_for_timeout(50)
        pytest.fail(f"tick request {number} was never sent")

    box.check()
    first = saving(1)
    box.uncheck()
    first.continue_()
    second = saving(2)
    with page.expect_response(lambda r: r.url.endswith("/shopping/")):
        second.continue_()

    page.unroute_all()
    page.reload()
    expect(box).not_to_be_checked()
    assert not ShoppingTick.objects.exists()
