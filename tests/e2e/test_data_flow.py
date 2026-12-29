import csv
import re

import pytest
from playwright.sync_api import Page, expect

from inventory.models import PartType
from inventory.services import stock
from inventory.tests.factories import make_location, make_part, make_stock

pytestmark = pytest.mark.e2e

PARTS_CSV = (
    "category,name,unit,tracked_individually,min_stock,supplier_url,price,notes\n"
    "Tools,Hammer,count,,,,,\n"
    "Tools,Saw,count,,,,,\n"
)


def _csv_upload(name: str, text: str) -> dict:
    return {"name": name, "mimeType": "text/csv", "buffer": text.encode()}


def test_import_preview_then_confirm(logged_in_page: Page, live_server) -> None:
    page = logged_in_page
    page.goto(f"{live_server.url}/data/")
    page.get_by_test_id("import-kind").select_option("parts")
    page.get_by_test_id("import-file").set_input_files(
        _csv_upload("parts.csv", PARTS_CSV)
    )
    page.get_by_test_id("import-preview").click()

    expect(page.get_by_test_id("import-row")).to_have_count(2)
    assert not PartType.objects.exists()  # a preview saves nothing

    page.get_by_test_id("import-confirm").click()
    expect(page.get_by_test_id("import-applied")).to_be_visible()
    assert set(PartType.objects.values_list("name", flat=True)) == {"Hammer", "Saw"}


def test_import_with_a_bad_row_is_rejected(logged_in_page: Page, live_server) -> None:
    page = logged_in_page
    page.goto(f"{live_server.url}/data/")
    page.get_by_test_id("import-kind").select_option("parts")
    page.get_by_test_id("import-file").set_input_files(
        _csv_upload("parts.csv", PARTS_CSV + "Tools,Drill,furlongs,,,,,\n")
    )
    page.get_by_test_id("import-preview").click()

    expect(page.get_by_test_id("import-rejected")).to_be_visible()
    expect(page.get_by_test_id("import-confirm")).to_have_count(0)
    assert not PartType.objects.exists()


def test_export_contains_the_data(logged_in_page: Page, live_server, tmp_path) -> None:
    part = make_part(name="Widget")
    stock.receive(part, make_location("Drawer 1"), 4)
    page = logged_in_page
    page.goto(f"{live_server.url}/data/")

    with page.expect_download() as download_info:
        page.get_by_test_id("export-parts").click()
    parts_path = tmp_path / "parts.csv"
    download_info.value.save_as(parts_path)
    with parts_path.open(newline="", encoding="utf-8") as handle:
        parts = list(csv.DictReader(handle))
    assert [row["name"] for row in parts] == ["Widget"]

    with page.expect_download() as download_info:
        page.get_by_test_id("export-stock").click()
    stock_path = tmp_path / "stock.csv"
    download_info.value.save_as(stock_path)
    with stock_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [(row["part"], row["location_path"], row["quantity"]) for row in rows] == [
        ("Widget", "Drawer 1", "4")
    ]


def test_labels_page_and_scan_landing(logged_in_page: Page, live_server) -> None:
    part = make_part(name="A long part name that needs all three lines of its label")
    room = make_location("Workshop at the back of the garden")
    make_stock(part, make_location("Cabinet of many small drawers", room), 9)
    make_stock(part, room, 1)
    page = logged_in_page

    page.goto(f"{live_server.url}/labels/")
    page.get_by_test_id("kind-part").click()
    picker = page.get_by_test_id("picker-form")
    picker.get_by_role("checkbox").first.check()

    label = page.get_by_test_id("label")
    expect(label).to_have_count(1)
    expect(label).to_have_attribute("data-code", part.code)
    expect(label.get_by_role("img")).to_be_visible()
    expect(page.get_by_test_id("print")).to_be_enabled()

    # Cropped codes are unscannable: the code stays 20 mm and nothing spills out.
    page.emulate_media(media="print")
    box = label.bounding_box()
    qr = label.get_by_role("img").bounding_box()
    assert qr["width"] == pytest.approx(20 * 96 / 25.4, abs=1)
    assert qr["height"] == pytest.approx(20 * 96 / 25.4, abs=1)
    for child in (label.get_by_role("img"), label.locator("code")):
        inner = child.bounding_box()
        assert inner["y"] >= box["y"]
        assert inner["y"] + inner["height"] <= box["y"] + box["height"]
    page.emulate_media(media="screen")

    page.goto(f"{live_server.url}/s/{part.code}/")
    expect(page).to_have_url(re.compile(rf"/catalog/parts/{part.pk}/$"))
    expect(page.get_by_test_id("part-name")).to_have_text(part.name)


def test_manual_scan_entry_opens_the_part(logged_in_page: Page, live_server) -> None:
    part = make_part(name="Scanned")
    page = logged_in_page

    page.goto(f"{live_server.url}/scan/")
    page.get_by_test_id("manual-form").locator("[name=code]").fill(part.code)
    page.get_by_test_id("manual-form").get_by_role("button").click()

    expect(page).to_have_url(re.compile(rf"/catalog/parts/{part.pk}/$"))
