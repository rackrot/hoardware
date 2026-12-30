import re

import pytest
from playwright.sync_api import Page, expect

from inventory.models import AttributeDefinition, Category, PartType, StockItem
from inventory.tests.factories import make_location
from projects.services import projects as project_service
from projects.services import reservations

pytestmark = pytest.mark.e2e


def test_category_attribute_part_and_stock_flow(
    logged_in_page: Page, live_server
) -> None:
    page = logged_in_page
    shelf = make_location("Shelf A")

    # Category, then an attribute on it.
    page.goto(f"{live_server.url}/catalog/categories/")
    page.get_by_test_id("category-form").locator("[name=name]").fill("Resistors")
    page.get_by_test_id("category-create").click()
    expect(page.get_by_test_id("attribute-form")).to_be_visible()  # its detail page
    category = Category.objects.get(name="Resistors")

    form = page.get_by_test_id("attribute-form")
    form.locator("[name=key]").fill("power")
    form.locator("[name=label]").fill("Power rating")
    form.locator("[name=type]").select_option("text")
    page.get_by_test_id("attribute-add").click()
    expect(page.get_by_test_id("attribute-row")).to_have_count(1)
    assert AttributeDefinition.objects.filter(category=category, key="power").exists()

    # A part in that category, with the attribute filled in.
    page.goto(f"{live_server.url}/catalog/parts/new/")
    page.get_by_test_id("category-pick").select_option(str(category.pk))
    page.get_by_test_id("category-pick-submit").click()
    form = page.get_by_test_id("part-form")
    form.locator("[name=name]").fill("10k resistor")
    form.locator("[name=unit]").select_option("count")
    form.locator("[name=attr_power]").fill("0.25W")
    page.get_by_test_id("part-save").click()

    expect(page.get_by_test_id("part-name")).to_have_text("10k resistor")
    expect(page.get_by_test_id("part-attributes")).to_contain_text("0.25W")
    part = PartType.objects.get(name="10k resistor")
    assert part.attributes == {"power": "0.25W"}

    # Receive stock.
    expect(page.get_by_test_id("no-stock")).to_be_visible()
    receive = page.get_by_test_id("receive-form")
    receive.locator("[name=receive-location]").select_option(str(shelf.pk))
    receive.locator("[name=receive-quantity]").fill("10")
    page.get_by_test_id("receive-submit").click()
    expect(page.get_by_test_id("on-hand")).to_have_text(re.compile(r"^10\b"))
    expect(page.get_by_test_id("available")).to_have_text(re.compile(r"^10\b"))
    item = StockItem.objects.get(part_type=part)
    assert item.quantity == 10

    # Adjust it down.
    page.get_by_test_id("adjust-details").locator("summary").click()
    adjust = page.get_by_test_id("adjust-form")
    adjust.locator("[name=adjust-item]").select_option(str(item.pk))
    adjust.locator("[name=adjust-delta]").fill("-3")
    page.get_by_test_id("adjust-submit").click()
    expect(page.get_by_test_id("on-hand")).to_have_text(re.compile(r"^7\b"))
    item.refresh_from_db()
    assert item.quantity == 7

    # A reservation lowers available but not on hand.
    project = project_service.create_project("Amp", [(part, 2)])
    reservations.reserve(project)
    page.reload()
    expect(page.get_by_test_id("on-hand")).to_have_text(re.compile(r"^7\b"))
    expect(page.get_by_test_id("reserved")).to_have_text(re.compile(r"^2\b"))
    expect(page.get_by_test_id("available")).to_have_text(re.compile(r"^5\b"))


def test_three_fast_taps_remove_three(logged_in_page: Page, live_server) -> None:
    from inventory.services import stock

    part = PartType.objects.create(
        category=Category.objects.create(name="Misc"), name="Nut", unit="count"
    )
    item = stock.receive(part, make_location("Bin"), 10)
    page = logged_in_page
    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")

    # Three clicks in one task: the second and third arrive while the first is in flight.
    page.get_by_test_id("quick-use").evaluate(
        "button => { button.click(); button.click(); button.click() }"
    )

    expect(page.get_by_test_id("on-hand")).to_have_text(re.compile(r"^7\b"))
    item.refresh_from_db()
    assert item.quantity == 7


def test_adjust_below_zero_is_refused_inline(logged_in_page: Page, live_server) -> None:
    from inventory.services import stock

    part = PartType.objects.create(
        category=Category.objects.create(name="Misc"), name="Bolt", unit="count"
    )
    item = stock.receive(part, make_location("Bin"), 2)
    page = logged_in_page

    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")
    page.get_by_test_id("adjust-details").locator("summary").click()
    adjust = page.get_by_test_id("adjust-form")
    adjust.locator("[name=adjust-item]").select_option(str(item.pk))
    adjust.locator("[name=adjust-delta]").fill("-5")
    page.get_by_test_id("adjust-submit").click()

    expect(adjust.get_by_test_id("form-errors")).to_be_visible()
    item.refresh_from_db()
    assert item.quantity == 2


def test_use_disables_once_nothing_is_left_to_take(
    logged_in_page: Page, live_server
) -> None:
    from inventory.services import stock

    part = PartType.objects.create(
        category=Category.objects.create(name="Misc"), name="Nut", unit="count"
    )
    stock.receive(part, make_location("Bin"), 1)
    page = logged_in_page
    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")
    expect(page.get_by_test_id("quick-use")).to_be_enabled()

    page.get_by_test_id("quick-use").click()

    expect(page.get_by_test_id("quick-use")).to_be_disabled()
    expect(page.get_by_test_id("quick-use-amount")).to_be_disabled()
    page.get_by_test_id("quick-add").click()
    expect(page.get_by_test_id("quick-use")).to_be_enabled()
