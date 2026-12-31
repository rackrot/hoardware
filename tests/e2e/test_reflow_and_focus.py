"""Every screen at 320px, and focus after an htmx swap replaces the control used."""

import pytest
from django.urls import reverse
from playwright.sync_api import Page, expect

from accounts.tokens import create_token
from audit.models import AuditEvent
from audit.undo import undo
from inventory.models import AttributeDefinition, PartType
from inventory.services import catalog, locations, stock
from inventory.tests.factories import make_location, make_part
from projects.services import projects, reservations

pytestmark = pytest.mark.e2e

# Elements past the right edge that no scrolling box holds: a clipping panel would
# hide them without ever giving the page a sideways scroll.
OVERFLOW = """() => {
  const width = document.documentElement.clientWidth;
  const scrolls = (el) => {
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      if (['auto', 'scroll'].includes(getComputedStyle(p).overflowX)) return true;
    }
    return false;
  };
  const wide = [...document.querySelectorAll('body *:not(.hw-sr, .hw-sr *, svg *)')]
    .filter((el) => el.getBoundingClientRect().right > width + 1 && !scrolls(el))
    .map((el) => `${el.tagName} ${el.className} ${el.textContent.trim().slice(0, 40)}`);
  if (document.documentElement.scrollWidth > width) wide.unshift('the page scrolls');
  return wide.slice(0, 5);
}"""

DUPLICATE_NAMES = """() => {
  const names = [...document.querySelectorAll('body *')]
    .filter((el) => el.getClientRects().length)
    .map((el) => getComputedStyle(el).viewTransitionName)
    .filter((name) => name !== 'none');
  return names.filter((name, i) => names.indexOf(name) !== i);
}"""


def seed(user) -> dict[str, str]:
    """A small workshop, written through the services so the audit log has events."""
    fasteners = catalog.create_category("Fasteners", "Bolts, nuts and washers")
    electrics = catalog.create_category("Electronics")
    filament = catalog.create_category("Filament")
    catalog.add_attribute(
        fasteners,
        key="thread",
        label="Thread",
        type=AttributeDefinition.Type.TEXT,
        choices=[],
        required=False,
    )
    shop = locations.create_location("Workshop")
    cabinet = locations.create_location("Bench cabinet", parent=shop)
    bins = [locations.create_location(n, parent=cabinet) for n in ("A1", "A2", "A3")]
    rack = locations.create_location("Filament rack under the window", parent=shop)

    bolt = catalog.create_part_type(
        fasteners,
        "Hex bolt M6 × 20 mm, stainless A2, fully threaded",
        PartType.Unit.COUNT,
        {"thread": "M6"},
        mark=PartType.Mark.BOLT,
        min_stock=50,
        price_micros=120000,
        supplier_url="https://example.com/catalogue/fasteners/hex-bolts/m6-20-a2-70",
        notes="Box of 200.\nTorque: 9 Nm.",
    )
    nut = catalog.create_part_type(
        fasteners,
        "Nyloc nut M6",
        PartType.Unit.COUNT,
        {},
        mark=PartType.Mark.NUT,
        min_stock=20,
    )
    fuse = catalog.create_part_type(
        electrics, "Blade fuse 10 A", PartType.Unit.COUNT, {}, mark=PartType.Mark.FUSE
    )
    wire = catalog.create_part_type(
        electrics,
        "Silicone wire 14 AWG red",
        PartType.Unit.METER,
        {},
        mark=PartType.Mark.WIRE,
        min_stock=10000,
    )
    pla = catalog.create_part_type(
        filament,
        "PLA filament 1.75 mm galaxy black",
        PartType.Unit.GRAM,
        {},
        mark=PartType.Mark.SPOOL,
        tracked_individually=True,
        min_stock=500000,
        price_micros=25000,
    )
    stock.receive(bolt, bins[0], 36)
    stock.receive(nut, bins[1], 85)
    stock.receive(fuse, bins[1], 4)
    stock.receive(wire, cabinet, 7500)
    stock.receive(pla, rack, 640000, label="SN-2041", initial_quantity=1000000)

    rover = projects.create_project(
        "Garden rover chassis",
        [(bolt, 60), (nut, 24), (wire, 3000), (fuse, 2)],
        description="Four wheels, one battery and far too many bolts.",
        status="active",
    )
    projects.create_project("Lamp", [(nut, 4)])
    reservations.reserve(rover, nut)
    token, _ = create_token(user, "Bench phone", read_only=False)
    part_path = reverse("inventory:part_detail", args=[bolt.pk])
    return {
        "dashboard": "/",
        "parts": "/catalog/",
        "part": part_path,
        "part-edit": reverse("inventory:part_edit", args=[bolt.pk]),
        "part-new": reverse("inventory:part_create") + f"?category={fasteners.pk}",
        "categories": "/catalog/categories/",
        "category": reverse("inventory:category_detail", args=[fasteners.pk]),
        "projects": "/projects/",
        "project": reverse("projects:detail", args=[rover.pk]),
        "project-done": reverse("projects:status", args=[rover.pk, "done"]),
        "shopping": "/shopping/",
        "locations": "/locations/",
        "location": reverse("inventory:location_detail", args=[cabinet.pk]),
        "labels": f"/labels/?kind=part&ids={bolt.pk},{nut.pk},{pla.pk}",
        "scan": "/scan/",
        "data": "/data/",
        "audit": "/audit/",
        "audit-event": reverse(
            "audit:detail", args=[AuditEvent.objects.order_by("-pk")[0].pk]
        ),
        "tokens": "/accounts/tokens/",
        "token-revoke": reverse("accounts:token-revoke", args=[token.pk]),
    }


def import_csv(page: Page, live_server, tmp_path) -> None:
    """Leave the page on an import preview, which only a POST reaches."""
    path = tmp_path / "parts.csv"
    path.write_text(
        "name,category,unit\nCable tie 200 mm,Fasteners,count\n,Fasteners,count\n"
    )
    page.goto(f"{live_server.url}/data/")
    page.locator('input[type="file"]').first.set_input_files(str(path))
    page.get_by_role("button", name="Preview").first.click()
    expect(page.get_by_test_id("import-summary")).to_be_visible()


def test_no_screen_scrolls_sideways_at_320px(
    logged_in_page: Page, live_server, user, tmp_path
) -> None:
    page = logged_in_page
    page.set_viewport_size({"width": 320, "height": 700})
    screens = seed(user)
    broken: dict[str, list[str]] = {}

    def check(name: str) -> None:
        page.wait_for_load_state("networkidle")
        if wide := page.evaluate(OVERFLOW) + page.evaluate(DUPLICATE_NAMES):
            broken[name] = wide

    for name, path in screens.items():
        page.goto(f"{live_server.url}{path}")
        check(name)
    import_csv(page, live_server, tmp_path)
    check("import")
    page.get_by_test_id("tab-more").click()
    check("more-menu")
    page.context.clear_cookies()
    page.goto(f"{live_server.url}/accounts/login/")
    check("login")

    assert broken == {}


def test_focus_comes_back_after_a_swap(logged_in_page: Page, live_server, user) -> None:
    page = logged_in_page
    screens = seed(user)

    page.goto(f"{live_server.url}{screens['project']}")
    row = page.get_by_test_id("bom-row").filter(has_text="Silicone wire")
    row.get_by_test_id("line-save").press("Enter")
    expect(page.get_by_test_id("notice")).to_contain_text("Saved")
    # The row was drawn again: the same button in the new copy has the focus.
    expect(row.get_by_test_id("line-save")).to_be_focused()
    row.get_by_test_id("line-remove").press("Enter")
    expect(row).to_have_count(0)
    expect(page.get_by_role("heading", name="Parts list")).to_be_focused()


def test_swapped_in_buttons_are_already_htmx_ones(
    logged_in_page: Page, live_server, user
) -> None:
    page = logged_in_page
    screens = seed(user)
    page.goto(f"{live_server.url}{screens['project']}")
    row = page.get_by_test_id("bom-row").filter(has_text="Silicone wire")
    remove = f"#line-remove-{row.get_attribute('data-part')}"
    # Use the new button at the first moment the browser could deliver input to it.
    # Before htmx has bound it, that submits the form natively and reloads the page.
    page.evaluate(
        """(selector) => {
            const old = document.querySelector(selector);
            // Other parts of the page swap too: wait for the one that redraws this button.
            const onSwap = () => {
                const button = document.querySelector(selector);
                if (button === old) return;
                document.removeEventListener('htmx:afterSwap', onSwap);
                setTimeout(() => button.click());
            };
            document.addEventListener('htmx:afterSwap', onSwap);
        }""",
        remove,
    )
    row.get_by_test_id("line-save").press("Enter")
    expect(row).to_have_count(0)
    # A reload would leave the focus on the page body.
    expect(page.get_by_role("heading", name="Parts list")).to_be_focused()


def test_a_refused_undo_focuses_the_link_to_the_change(
    logged_in_page: Page, live_server
) -> None:
    page = logged_in_page
    part = make_part(name="Nut")
    shelf = make_location("Shelf")
    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")
    receive = page.get_by_test_id("receive-form")
    receive.locator("[name=receive-location]").select_option(str(shelf.pk))
    receive.locator("[name=receive-quantity]").fill("10")
    page.get_by_test_id("receive-submit").click()
    expect(page.get_by_test_id("toast-undo")).to_be_visible()
    # Undone elsewhere in the meantime, so the toast's Undo is refused.
    undo(AuditEvent.objects.latest("pk"))

    page.get_by_test_id("toast-undo").press("Enter")
    expect(page.get_by_role("link", name="See the change")).to_be_focused()
