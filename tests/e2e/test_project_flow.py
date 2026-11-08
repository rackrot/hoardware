import re

import pytest
from playwright.sync_api import Page, expect

from inventory.tests.factories import make_part
from projects.models import Project
from projects.tests.helpers import planned, stocked

pytestmark = pytest.mark.e2e


def _starts_with(n: int) -> re.Pattern[str]:
    return re.compile(rf"^\s*{n}\b")


def _block_part_picker_load(page: Page) -> None:
    """Work around the part picker's on-load fetch wiping the BOM (see the xfail test
    below), so the rest of the project flow can be exercised."""
    page.route("**/projects/part-search/**", lambda route: route.abort())


@pytest.mark.xfail(
    strict=True,
    reason="projects/detail.html:45 part picker hx-trigger=load inherits "
    "hx-target=#bom from the form and replaces the BOM with option tags",
)
def test_bom_survives_page_load(logged_in_page: Page, live_server) -> None:
    project = planned((stocked(5, name="Plenty"), 3), name="Robot")

    with logged_in_page.expect_response("**/projects/part-search/**"):
        logged_in_page.goto(f"{live_server.url}/projects/{project.pk}/")
    logged_in_page.wait_for_load_state("networkidle")

    expect(logged_in_page.get_by_test_id("bom-table")).to_be_visible(timeout=1500)


def test_reserve_short_line_done_and_undo(logged_in_page: Page, live_server) -> None:
    page = logged_in_page
    _block_part_picker_load(page)
    plenty = stocked(5, name="Plenty")
    scarce = make_part(name="Scarce")  # no stock at all
    project = planned((plenty, 3), (scarce, 2), name="Robot")

    page.goto(f"{live_server.url}/projects/{project.pk}/")
    expect(page.get_by_test_id("bom-row")).to_have_count(2)
    expect(page.get_by_test_id("summary-short")).to_contain_text("1")

    page.get_by_test_id("reserve-all").click()
    plenty_row = page.locator(f'[data-testid=bom-row][data-part="{plenty.pk}"]')
    scarce_row = page.locator(f'[data-testid=bom-row][data-part="{scarce.pk}"]')
    expect(plenty_row.get_by_test_id("line-held")).to_have_text(_starts_with(3))
    expect(scarce_row.get_by_test_id("line-held")).to_have_text(_starts_with(0))
    expect(scarce_row.get_by_test_id("line-status")).to_have_attribute(
        "data-state", "short"
    )
    plenty.refresh_from_db()
    assert plenty.reserved == 3

    # Done with a shortfall is refused until the user accepts a partial finish.
    page.get_by_test_id("status-done").click()
    expect(page.get_by_test_id("shortfall-item")).to_have_count(1)
    project.refresh_from_db()
    assert project.status != Project.Status.DONE
    page.get_by_test_id("allow-partial").click()

    project.refresh_from_db()
    assert project.status == Project.Status.DONE
    plenty.refresh_from_db()
    assert (plenty.on_hand, plenty.reserved) == (2, 0)

    # Undo the completion from the audit log.
    page.goto(f"{live_server.url}/audit/")
    page.get_by_test_id("audit-row").filter(has_text="project.complete").get_by_role(
        "link"
    ).click()
    completion_url = page.url
    page.get_by_test_id("undo-button").click()
    expect(page).not_to_have_url(completion_url)  # lands on the new undo event
    page.goto(completion_url)
    expect(page.get_by_test_id("already-undone")).to_be_visible(timeout=1500)

    project.refresh_from_db()
    assert project.status != Project.Status.DONE
    plenty.refresh_from_db()
    assert (plenty.on_hand, plenty.reserved) == (5, 3)

    page.goto(f"{live_server.url}/catalog/parts/{plenty.pk}/")
    expect(page.get_by_test_id("on-hand")).to_have_text(_starts_with(5))
