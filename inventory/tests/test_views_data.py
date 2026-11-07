import csv
import io
import os
import time
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from audit.models import AuditEvent
from inventory import csvio, views_data
from inventory.models import Category, Location, PartType, StockItem
from inventory.services import catalog, locations, stock
from inventory.tests.factories import make_photo

pytestmark = pytest.mark.django_db

TOKEN = "a" * 32
PARTS = (
    "category,name,unit,tracked_individually,min_stock,supplier_url,price,notes\n"
    "Tools,Hammer,count,,,,,\n"
    "Tools,Saw,count,,,,,\n"
)


@pytest.fixture(autouse=True)
def import_dir(settings, tmp_path):
    settings.HOARDWARE_IMPORT_DIR = tmp_path / "imports"
    return settings.HOARDWARE_IMPORT_DIR


def stored_files(import_dir):
    return sorted(import_dir.glob("*")) if import_dir.exists() else []


def upload(client, content: bytes | str, kind="parts", name="x.csv"):
    if isinstance(content, str):
        content = content.encode()
    return client.post(
        reverse("inventory:data_import"),
        {"kind": kind, "file": SimpleUploadedFile(name, content, "text/csv")},
    )


def confirm(client, response=None, preview_id=None):
    preview_id = preview_id or client.session[views_data.SESSION_KEY]["id"]
    return client.post(
        reverse("inventory:data_import_confirm"), {"preview": preview_id}
    )


def csrf_client(user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    client.cookies["csrftoken"] = TOKEN
    return client


def test_every_data_url_requires_login(db):
    anon = Client()
    urls = [
        reverse("inventory:data_index"),
        *(reverse(f"inventory:data_export_{n}") for n in views_data.EXPORTS),
    ]
    for url in urls:
        assert anon.get(url)["Location"].startswith("/accounts/login/"), url
    for name in ("data_import", "data_import_confirm"):
        response = anon.post(reverse(f"inventory:{name}"), {"kind": "parts"})
        assert response.status_code == 302 and "/login" in response["Location"]
    assert not PartType.objects.exists()


def test_exports_are_csv_attachments_with_bom_and_escaped_cells(client_logged_in):
    cat = catalog.create_category("=Cat")
    catalog.create_part_type(cat, "+Part", "count", {})
    response = client_logged_in.get(reverse("inventory:data_export_parts"))
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    assert "attachment" in response["Content-Disposition"]
    body = b"".join(response.streaming_content)
    assert body.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
    assert rows[1][:2] == ["'=Cat", "'+Part"]
    for name in ("stock", "locations", "projects"):
        r = client_logged_in.get(reverse(f"inventory:data_export_{name}"))
        assert r.status_code == 200 and b"".join(r.streaming_content)


def test_preview_writes_nothing_then_confirm_applies_once(
    client_logged_in, user, import_dir
):
    response = upload(client_logged_in, PARTS)
    assert response.status_code == 200
    assert not PartType.objects.exists() and not AuditEvent.objects.exists()
    [path] = stored_files(import_dir)
    assert path.suffix == ".csv"
    uuid.UUID(path.stem)
    pending = client_logged_in.session[views_data.SESSION_KEY]
    assert pending["user_id"] == user.pk and pending["id"] == path.stem
    assert len(pending["sha256"]) == 64

    response = confirm(client_logged_in)
    assert response.status_code == 200
    assert PartType.objects.count() == 2
    event = AuditEvent.objects.get()
    assert event.source == "import" and event.user_id == user.pk
    assert stored_files(import_dir) == []
    assert views_data.SESSION_KEY not in client_logged_in.session

    replay = confirm(client_logged_in, preview_id=pending["id"])
    assert replay.status_code == 422
    assert PartType.objects.count() == 2 and AuditEvent.objects.count() == 1


def test_rejected_file_stores_nothing_and_reports_the_line(
    client_logged_in, import_dir
):
    bad = PARTS + "Tools,Drill,furlongs,,,,,\n"
    response = upload(client_logged_in, bad)
    assert response.status_code == 422
    errors = response.context["plan"].errors
    assert [e.line for e in errors] == [4]
    assert stored_files(import_dir) == []
    assert views_data.SESSION_KEY not in client_logged_in.session
    assert not PartType.objects.exists()


@pytest.mark.parametrize(
    "content",
    [
        b"\xff\xfe\x00bad",
        b"category,name,unit\n",
        b"",
        b"category,name,unit\nA,B\x00,count\n",
    ],
)
def test_unreadable_uploads_are_422_not_500(client_logged_in, import_dir, content):
    response = upload(client_logged_in, content)
    assert response.status_code == 422
    assert stored_files(import_dir) == [] and not PartType.objects.exists()


def test_unknown_kind_or_missing_file_is_422(client_logged_in):
    url = reverse("inventory:data_import")
    assert client_logged_in.post(url, {"kind": "nope"}).status_code == 422
    assert client_logged_in.post(url, {"kind": "parts"}).status_code == 422


def test_confirm_without_or_with_wrong_preview_does_nothing(
    client_logged_in, import_dir
):
    url = reverse("inventory:data_import_confirm")
    assert client_logged_in.post(url, {"preview": "x"}).status_code == 422
    upload(client_logged_in, PARTS)
    other = str(uuid.uuid4())
    assert client_logged_in.post(url, {"preview": other}).status_code == 422
    assert len(stored_files(import_dir)) == 1  # the real preview is still pending
    assert confirm(client_logged_in).status_code == 200


def test_another_user_cannot_confirm_a_preview(client_logged_in, import_dir):
    upload(client_logged_in, PARTS)
    pending = dict(client_logged_in.session[views_data.SESSION_KEY])

    other = get_user_model().objects.create_user("other", password="pw")  # noqa: S106
    intruder = Client()
    intruder.force_login(other)
    # No pending entry in their own session.
    assert confirm(intruder, preview_id=pending["id"]).status_code == 422
    # Even a session entry copied from the owner is refused: it names a different user.
    session = intruder.session
    session[views_data.SESSION_KEY] = pending
    session.save()
    assert confirm(intruder, preview_id=pending["id"]).status_code == 422
    assert not PartType.objects.exists() and not AuditEvent.objects.exists()


def test_expired_preview_is_refused_and_removed(client_logged_in, import_dir):
    upload(client_logged_in, PARTS)
    session = client_logged_in.session
    session[views_data.SESSION_KEY]["expires"] = time.time() - 1
    session.save()
    assert confirm(client_logged_in).status_code == 422
    assert not PartType.objects.exists()
    assert stored_files(import_dir) == []


def test_tampered_preview_file_is_refused(client_logged_in, import_dir):
    upload(client_logged_in, PARTS)
    [path] = stored_files(import_dir)
    path.write_bytes(PARTS.replace("Hammer", "Anvil").encode())
    assert confirm(client_logged_in).status_code == 422
    assert not PartType.objects.exists()


def test_pending_id_cannot_escape_the_import_directory(
    client_logged_in, import_dir, tmp_path
):
    upload(client_logged_in, PARTS)
    outside = tmp_path / "evil.csv"
    outside.write_text(PARTS)
    session = client_logged_in.session
    session[views_data.SESSION_KEY]["id"] = "../evil"
    session.save()
    assert confirm(client_logged_in, preview_id="../evil").status_code == 422
    assert outside.exists() and not PartType.objects.exists()


def test_data_changed_under_the_preview_aborts_without_writes(
    client_logged_in, import_dir
):
    cat = catalog.create_category("Fasteners")
    part = catalog.create_part_type(cat, "Bolt", "count", {})
    stock_csv = "category,part,location_path,quantity,label,code\nFasteners,Bolt,Shop > Bin,5,,\n"
    response = upload(client_logged_in, stock_csv, kind="stock")
    assert response.status_code == 200
    events = AuditEvent.objects.count()

    part.delete()
    cat.delete()  # the referenced category is gone

    response = confirm(client_logged_in)
    assert response.status_code == 422
    assert not Location.objects.filter(name="Shop").exists()
    assert not StockItem.objects.exists()
    assert AuditEvent.objects.count() == events
    assert stored_files(import_dir) == []
    assert confirm(client_logged_in, preview_id="x").status_code == 422


def test_stock_confirm_is_one_audited_import_and_verify_stock_is_clean(
    client_logged_in,
):
    from django.core.management import call_command

    cat = catalog.create_category("Fasteners")
    catalog.create_part_type(cat, "Bolt", "count", {})
    catalog.create_part_type(cat, "Nut", "count", {})
    before = AuditEvent.objects.count()
    csv_text = (
        "category,part,location_path,quantity,label,code\n"
        "Fasteners,Bolt,Shop > Bin 1,5,,\nFasteners,Nut,Shop > Bin 2,7,,\n"
    )
    upload(client_logged_in, csv_text, kind="stock")
    assert confirm(client_logged_in).status_code == 200
    assert AuditEvent.objects.count() == before + 1
    assert AuditEvent.objects.latest("id").source == "import"
    assert StockItem.objects.count() == 2
    call_command("verify_stock")


def test_expired_files_are_cleaned_on_upload(client_logged_in, import_dir):
    import_dir.mkdir(parents=True)
    old = import_dir / f"{uuid.uuid4()}.csv"
    fresh = import_dir / f"{uuid.uuid4()}.csv"
    foreign = import_dir / "notes.txt"
    for path in (old, fresh, foreign):
        path.write_text("x")
    two_hours_ago = time.time() - 2 * 3600
    os.utime(old, (two_hours_ago, two_hours_ago))
    os.utime(foreign, (two_hours_ago, two_hours_ago))
    upload(client_logged_in, PARTS)
    assert not old.exists()
    assert fresh.exists() and foreign.exists()


def test_a_new_preview_replaces_the_pending_one(client_logged_in, import_dir):
    upload(client_logged_in, PARTS)
    first = client_logged_in.session[views_data.SESSION_KEY]["id"]
    upload(client_logged_in, PARTS.replace("Hammer", "Anvil"))
    [path] = stored_files(import_dir)
    assert path.stem != first
    assert confirm(client_logged_in, preview_id=first).status_code == 422
    assert confirm(client_logged_in).status_code == 200
    assert PartType.objects.filter(name="Anvil").exists()


def test_oversized_upload_is_stopped_before_parsing(user, import_dir, monkeypatch):
    from django.core.files.uploadhandler import TemporaryFileUploadHandler

    def boom(*a, **k):
        raise AssertionError("temp file handler used")

    monkeypatch.setattr(TemporaryFileUploadHandler, "new_file", boom)
    monkeypatch.setattr(csvio, "MAX_BYTES", 100)
    client = csrf_client(user)
    huge = SimpleUploadedFile("x.csv", b"0" * (100 + 70 * 1024), "text/csv")
    response = client.post(
        reverse("inventory:data_import"),
        {"csrfmiddlewaretoken": TOKEN, "kind": "parts", "file": huge},
    )
    assert response.status_code == 422
    # Over the cap but inside the multipart allowance: the importer refuses it.
    over = SimpleUploadedFile("x.csv", PARTS.encode() * 3, "text/csv")
    response = client.post(
        reverse("inventory:data_import"),
        {"csrfmiddlewaretoken": TOKEN, "kind": "parts", "file": over},
    )
    assert response.status_code == 422
    assert stored_files(import_dir) == [] and not PartType.objects.exists()


def test_csrf_is_enforced_with_a_form_field_token(user, import_dir):
    client = csrf_client(user)
    url = reverse("inventory:data_import")
    payload = {"kind": "parts"}
    no_token = client.post(
        url, {**payload, "file": SimpleUploadedFile("x.csv", PARTS.encode())}
    )
    assert no_token.status_code == 403
    bad = client.post(
        url,
        {
            "csrfmiddlewaretoken": "b" * 32,
            **payload,
            "file": SimpleUploadedFile("x.csv", PARTS.encode()),
        },
    )
    assert bad.status_code == 403
    assert stored_files(import_dir) == []
    ok = client.post(
        url,
        {
            "csrfmiddlewaretoken": TOKEN,
            **payload,
            "file": SimpleUploadedFile("x.csv", PARTS.encode()),
        },
    )
    assert ok.status_code == 200
    forged = client.post(
        reverse("inventory:data_import_confirm"),
        {"preview": client.session[views_data.SESSION_KEY]["id"]},
    )
    assert forged.status_code == 403
    assert len(stored_files(import_dir)) == 1  # the preview is still pending, untouched
    assert not PartType.objects.exists()


def test_parts_round_trip_through_the_views_keeps_photos(client_logged_in):
    cat = catalog.create_category("Fasteners")
    part = catalog.create_part_type(cat, "Bolt", "count", {}, notes="a")
    photo = make_photo(part, is_primary=True)
    stock.receive(part, locations.ensure_path(["Shop"]), 3)

    export = b"".join(
        client_logged_in.get(reverse("inventory:data_export_parts")).streaming_content
    )
    upload(client_logged_in, export.replace(b",a\r\n", b",b\r\n"))
    assert confirm(client_logged_in).status_code == 200
    part.refresh_from_db()
    photo.refresh_from_db()
    assert part.notes == "b" and part.on_hand == 3
    assert photo.removed_at is None and photo.is_primary
    assert Category.objects.count() == 1


def test_data_page_renders_for_a_logged_in_user(client_logged_in):
    assert client_logged_in.get(reverse("inventory:data_index")).status_code == 200
    assert client_logged_in.post(reverse("inventory:data_index")).status_code == 405


def test_confirm_racing_the_same_preview_applies_exactly_once(
    client_logged_in, import_dir, monkeypatch
):
    from django.core.management import call_command

    cat = catalog.create_category("Fasteners")
    catalog.create_part_type(cat, "Bolt", "count", {})
    upload(
        client_logged_in,
        "category,part,location_path,quantity,label,code\nFasteners,Bolt,Shop > Bin,5,,\n",
        kind="stock",
    )
    pending = client_logged_in.session[views_data.SESSION_KEY]
    events = AuditEvent.objects.count()
    second = Client()
    second.cookies = client_logged_in.cookies  # same session cookie
    responses = []
    real = csvio.apply_import

    def racing(*args, **kwargs):
        # A second confirm arrives while the first is inside apply_import.
        responses.append(
            second.post(
                reverse("inventory:data_import_confirm"), {"preview": pending["id"]}
            )
        )
        return real(*args, **kwargs)

    monkeypatch.setattr(csvio, "apply_import", racing)
    first = confirm(client_logged_in, preview_id=pending["id"])
    assert first.status_code == 200
    assert [r.status_code for r in responses] == [422]
    assert AuditEvent.objects.count() == events + 1
    assert StockItem.objects.get().quantity == 5
    assert stored_files(import_dir) == []
    call_command("verify_stock")


def test_expired_purge_also_removes_stale_claimed_files(client_logged_in, import_dir):
    import_dir.mkdir(parents=True)
    claimed = import_dir / f"{uuid.uuid4()}.applying"
    claimed.write_text("x")
    old = time.time() - 2 * 3600
    os.utime(claimed, (old, old))
    upload(client_logged_in, PARTS)
    assert not claimed.exists()
