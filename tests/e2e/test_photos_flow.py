import re
from pathlib import Path

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from playwright.sync_api import Page, expect

from inventory.models import PartPhoto
from inventory.services import photos
from inventory.tests.factories import make_part

pytestmark = pytest.mark.e2e


@pytest.fixture
def part(db):
    return make_part(name="Photographed")


@pytest.fixture
def photo(part, png_file) -> PartPhoto:
    upload = SimpleUploadedFile("p.png", Path(png_file).read_bytes(), "image/png")
    return photos.add_photo(part, upload)


def _live_photos(part) -> int:
    return PartPhoto.objects.filter(part_type=part, removed_at__isnull=True).count()


def test_upload_png_shows_in_gallery_and_list_thumbnail(
    logged_in_page: Page, live_server, part, png_file
) -> None:
    page = logged_in_page
    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")
    expect(page.get_by_test_id("photo-empty")).to_be_visible()

    page.get_by_test_id("photo-file").set_input_files(png_file)
    page.get_by_test_id("photo-upload").click()

    expect(page.get_by_test_id("photo-item")).to_have_count(1)
    expect(page.locator("#part-tile img")).to_have_count(1)  # the mark gives way
    assert _live_photos(part) == 1

    # The part page has already cached the thumbnail, so the list may only revalidate it.
    page.goto(f"{live_server.url}/catalog/")
    img = page.get_by_test_id("part-row").locator("img")
    expect(img).to_have_attribute("src", f"/photos/part/{part.pk}/thumb/")
    expect(img).not_to_have_js_property("naturalWidth", 0)
    response = page.request.get(f"{live_server.url}/photos/part/{part.pk}/thumb/")
    assert response.status == 200
    assert response.headers["content-type"] == "image/webp"


def test_fake_png_is_rejected_inline(
    logged_in_page: Page, live_server, part, tmp_path
) -> None:
    fake = tmp_path / "fake.png"
    fake.write_text("this is not an image")
    page = logged_in_page
    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")

    page.get_by_test_id("photo-file").set_input_files(str(fake))
    page.get_by_test_id("photo-upload").click()

    expect(page.get_by_test_id("photo-status")).not_to_be_empty()
    expect(page.get_by_test_id("photo-item")).to_have_count(0)
    assert _live_photos(part) == 0


def test_remove_then_undo_from_audit(
    logged_in_page: Page, live_server, part, photo
) -> None:
    page = logged_in_page
    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")
    expect(page.get_by_test_id("photo-item")).to_have_count(1)

    page.get_by_test_id("photo-remove").click()  # no confirm: the audit log undoes it
    expect(page.get_by_test_id("photo-empty")).to_be_visible()
    assert _live_photos(part) == 0

    page.goto(f"{live_server.url}/audit/")
    page.get_by_test_id("audit-row").filter(has_text="photo.remove").get_by_role(
        "link"
    ).click()
    removal_url = page.url
    page.get_by_test_id("undo-button").click()
    expect(page).not_to_have_url(removal_url)  # lands on the new undo event

    assert _live_photos(part) == 1
    page.goto(f"{live_server.url}/catalog/parts/{part.pk}/")
    expect(page.get_by_test_id("photo-item")).to_have_count(1)


def test_logout_protects_photo_files(logged_in_page: Page, live_server, photo) -> None:
    page = logged_in_page
    assert page.request.get(f"{live_server.url}/photos/{photo.pk}/").ok

    page.goto(live_server.url)
    page.get_by_test_id("nav-logout").click()
    page.goto(f"{live_server.url}/photos/{photo.pk}/")

    expect(page.get_by_test_id("login-form")).to_be_visible()
    expect(page).to_have_url(re.compile(r"/accounts/login/"))
