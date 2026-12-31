import io

import pytest
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.urls import reverse

from audit.models import AuditEvent
from audit.undo import undo
from inventory.models import PartPhoto
from inventory.services import photos as service
from inventory.tests.factories import make_part
from inventory.tests.test_photo_processing import image_bytes

pytestmark = pytest.mark.django_db


def png(color=(10, 20, 30)):
    return SimpleUploadedFile(
        "x.png", image_bytes("PNG", color=color), content_type="image/png"
    )


def distinct(i: int):
    return png((i * 20 % 256, i * 7 % 256, i * 3 % 256))


def add(part, color=(10, 20, 30)):
    return service.add_photo(part, io.BytesIO(image_bytes(color=color)))


@pytest.fixture
def part(client_logged_in):
    return make_part()


@pytest.fixture
def photo(part):
    return add(part)


def post_endpoints(part, photo):
    return [
        reverse("inventory:photo_upload", args=[part.pk]),
        reverse("inventory:photo_reorder", args=[part.pk]),
        reverse("inventory:photo_remove", args=[part.pk, photo.pk]),
        reverse("inventory:photo_primary", args=[part.pk, photo.pk]),
        reverse("inventory:photo_caption", args=[part.pk, photo.pk]),
    ]


def test_anonymous_is_redirected_and_nothing_is_written(part, photo):
    client = Client()  # the `client` fixture is already logged in via `part`
    events = AuditEvent.objects.count()
    gets = [
        f"/photos/{photo.pk}/",
        f"/photos/{photo.pk}/thumb/",
        f"/photos/part/{part.pk}/thumb/",
        f"/photos/part/{part.pk}/gallery/",
    ]
    for url in gets + post_endpoints(part, photo):
        method = client.get if url in gets else client.post
        response = method(url, {"image": png(), "caption": "x"})
        assert response.status_code == 302, url
        assert "/login" in response["Location"], url
    photo.refresh_from_db()
    assert photo.removed_at is None
    assert PartPhoto.objects.count() == 1
    assert AuditEvent.objects.count() == events


def test_serve_headers_and_etag(client_logged_in, photo):
    for url, variant in (
        (f"/photos/{photo.pk}/", "full"),
        (f"/photos/{photo.pk}/thumb/", "thumb"),
    ):
        response = client_logged_in.get(url)
        assert response.status_code == 200
        assert response["Content-Type"] == "image/webp"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Cache-Control"] == "private, max-age=86400"
        assert "Cookie" in response["Vary"]
        assert response["ETag"] == f'"{photo.sha256}-{variant}"'
        assert b"".join(response.streaming_content)[:4] == b"RIFF"


def test_matching_etag_gives_304_without_opening_file(
    client_logged_in, photo, monkeypatch
):
    etag = f'"{photo.sha256}-full"'

    def boom(*a, **k):
        raise AssertionError("file opened")

    monkeypatch.setattr(default_storage, "open", boom)
    response = client_logged_in.get(
        f"/photos/{photo.pk}/", headers={"If-None-Match": etag}
    )
    assert response.status_code == 304
    # The thumb has a different ETag, so the full ETag does not match it.
    monkeypatch.undo()
    other = client_logged_in.get(
        f"/photos/{photo.pk}/thumb/", headers={"If-None-Match": etag}
    )
    assert other.status_code == 200


def test_removed_unknown_and_missing_file_are_404(client_logged_in, part, photo):
    default_storage.delete(photo.file.name)
    assert client_logged_in.get(f"/photos/{photo.pk}/").status_code == 404
    assert client_logged_in.get("/photos/99999/").status_code == 404
    other = add(part, (200, 1, 1))
    service.remove_photo(other)
    assert client_logged_in.get(f"/photos/{other.pk}/").status_code == 404
    assert client_logged_in.get(f"/photos/{other.pk}/thumb/").status_code == 404


def test_no_media_route(client_logged_in, photo):
    assert client_logged_in.get("/media/photos/x.webp").status_code == 404
    assert client_logged_in.get(f"/media/{photo.file.name}").status_code == 404


def test_part_thumb_placeholder_then_primary(client_logged_in, part):
    response = client_logged_in.get(f"/photos/part/{part.pk}/thumb/")
    assert response.status_code == 200
    assert response["Content-Type"] == "image/svg+xml"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert b"<script" not in response.content
    photo = add(part)
    response = client_logged_in.get(f"/photos/part/{part.pk}/thumb/")
    assert response["Content-Type"] == "image/webp"
    assert (
        b"".join(response.streaming_content)
        == default_storage.open(photo.thumb.name).read()
    )


def test_part_thumb_survives_undoing_the_first_upload(client_logged_in, part):
    add(part, (1, 1, 1))
    first_add = AuditEvent.objects.latest("id")
    add(part, (2, 2, 2))  # not primary
    undo(first_add)
    response = client_logged_in.get(f"/photos/part/{part.pk}/thumb/")
    assert response["Content-Type"] == "image/webp"


def test_part_thumb_falls_back_when_file_missing(client_logged_in, part, photo):
    default_storage.delete(photo.thumb.name)
    response = client_logged_in.get(f"/photos/part/{part.pk}/thumb/")
    assert response["Content-Type"] == "image/svg+xml"


def test_unknown_part_and_foreign_photo_are_404(client_logged_in, part, photo):
    other = make_part()
    assert client_logged_in.get("/photos/part/99999/gallery/").status_code == 404
    url = reverse("inventory:photo_remove", args=[other.pk, photo.pk])
    assert (
        client_logged_in.post(url).status_code == 422
    )  # stale/foreign: message, no change
    photo.refresh_from_db()
    assert photo.removed_at is None


def test_gallery_lists_live_photos(client_logged_in, part, photo):
    gone = add(part, (1, 200, 1))
    service.remove_photo(gone)
    response = client_logged_in.get(f"/photos/part/{part.pk}/gallery/")
    assert response.status_code == 200
    assert [r["photo"].pk for r in response.context["rows"]] == [photo.pk]


def test_upload_valid_png(client_logged_in, part):
    events = AuditEvent.objects.count()
    response = client_logged_in.post(
        f"/photos/part/{part.pk}/upload/", {"image": png(), "caption": "front"}
    )
    assert response.status_code == 200
    assert response["HX-Trigger"] == "photos-changed"
    created = PartPhoto.objects.get()
    assert created.caption == "front" and created.is_primary
    assert default_storage.exists(created.file.name)
    assert AuditEvent.objects.count() == events + 1


def stored_count():
    if not default_storage.exists("photos"):
        return 0
    return sum(
        len(default_storage.listdir(f"photos/{s}")[1])
        for s in default_storage.listdir("photos")[0]
    )


@pytest.mark.django_db(transaction=True)
def test_upload_processes_the_image_outside_any_transaction(
    client_logged_in, part, monkeypatch
):
    """Else a later failure rolls the row back past the file cleanup, and processing
    holds the write lock."""
    inside = []
    process = service.process

    def spy(data):
        inside.append(connection.in_atomic_block)
        return process(data)

    monkeypatch.setattr(service, "process", spy)

    client_logged_in.post(f"/photos/part/{part.pk}/upload/", {"image": png()})

    assert inside == [False]


@pytest.mark.parametrize("name", ["x.png", "x.svg"])
def test_upload_non_image_rejected(client_logged_in, part, name):
    bad = SimpleUploadedFile(name, b"not an image at all", content_type="image/png")
    response = client_logged_in.post(f"/photos/part/{part.pk}/upload/", {"image": bad})
    assert response.status_code == 422
    assert PartPhoto.objects.count() == 0
    assert stored_count() == 0


def test_upload_missing_file_and_long_caption_rejected(client_logged_in, part):
    url = f"/photos/part/{part.pk}/upload/"
    assert client_logged_in.post(url, {"caption": "x"}).status_code == 422
    assert (
        client_logged_in.post(url, {"image": png(), "caption": "c" * 201}).status_code
        == 422
    )
    assert PartPhoto.objects.count() == 0


TOKEN = "a" * 32


def csrf_client(user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    client.cookies["csrftoken"] = TOKEN
    return client


def test_oversized_upload_stops_before_any_temp_file(user, part, settings, monkeypatch):
    from django.core.files.uploadhandler import TemporaryFileUploadHandler

    def boom(*a, **k):
        raise AssertionError("temp file handler used")

    monkeypatch.setattr(TemporaryFileUploadHandler, "new_file", boom)
    settings.HOARDWARE_PHOTO_MAX_BYTES = 100
    big = SimpleUploadedFile(
        "x.png", b"0" * (100 + 70 * 1024), content_type="image/png"
    )
    response = csrf_client(user).post(
        f"/photos/part/{part.pk}/upload/",
        {"image": big},
        headers={"X-CSRFToken": TOKEN},
    )
    assert response.status_code == 422
    assert PartPhoto.objects.count() == 0
    # Within the multipart allowance but over the cap: the form rejects it.
    small = SimpleUploadedFile("x.png", b"0" * 200, content_type="image/png")
    response = csrf_client(user).post(
        f"/photos/part/{part.pk}/upload/",
        {"image": small},
        headers={"X-CSRFToken": TOKEN},
    )
    assert response.status_code == 422


def test_cap_handler_counts_bytes_without_content_length(settings):
    from django.core.files.uploadhandler import StopUpload

    from inventory.views_photos import _CappedMemoryHandler

    settings.HOARDWARE_PHOTO_MAX_BYTES = 10
    handler = _CappedMemoryHandler()
    handler.new_file("image", "x.png", "image/png", None)
    handler.receive_data_chunk(b"0" * 10, 0)
    with pytest.raises(StopUpload):
        for i in range(
            1000
        ):  # chunks keep coming; the limit is hit regardless of headers
            handler.receive_data_chunk(b"0" * 1024, i)
    assert handler.exceeded


def test_upload_csrf_still_enforced(user, part):
    url = f"/photos/part/{part.pk}/upload/"
    client = csrf_client(user)
    assert client.post(url, {"image": png()}).status_code == 403
    bad = client.post(url, {"image": png()}, headers={"X-CSRFToken": "b" * 32})
    assert bad.status_code == 403
    assert PartPhoto.objects.count() == 0
    ok = client.post(url, {"image": png()}, headers={"X-CSRFToken": TOKEN})
    assert ok.status_code == 200


def test_part_thumb_revalidates_after_primary_changes(client_logged_in, part, photo):
    url = f"/photos/part/{part.pk}/thumb/"
    first = client_logged_in.get(url)
    assert "no-cache" in first["Cache-Control"]
    etag = first["ETag"]
    assert client_logged_in.get(url, headers={"If-None-Match": etag}).status_code == 304
    assert (
        client_logged_in.get(url, headers={"If-None-Match": f"W/{etag}"}).status_code
        == 304
    )
    second = add(part, (200, 1, 1))
    service.set_primary(second)
    response = client_logged_in.get(url, headers={"If-None-Match": etag})
    assert response.status_code == 200
    assert response["ETag"] == f'"{second.sha256}-thumb"'
    assert (
        b"".join(response.streaming_content)
        == default_storage.open(second.thumb.name).read()
    )


def test_part_thumb_placeholder_etag_304(client_logged_in, part):
    url = f"/photos/part/{part.pk}/thumb/"
    etag = client_logged_in.get(url)["ETag"]
    assert client_logged_in.get(url, headers={"If-None-Match": etag}).status_code == 304


def test_head_works_on_image_views(client_logged_in, part, photo):
    assert client_logged_in.head(f"/photos/{photo.pk}/").status_code == 200
    assert client_logged_in.head(f"/photos/part/{part.pk}/thumb/").status_code == 200


def test_storage_failure_is_503_not_500(client_logged_in, part, monkeypatch):
    def fail(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(default_storage, "save", fail)
    response = client_logged_in.post(
        f"/photos/part/{part.pk}/upload/", {"image": png()}
    )
    assert response.status_code == 503
    assert PartPhoto.objects.count() == 0


def test_stale_action_renders_gallery_with_message(client_logged_in, part, photo):
    service.remove_photo(photo)
    for name in ("photo_remove", "photo_primary", "photo_caption"):
        url = reverse(f"inventory:{name}", args=[part.pk, photo.pk])
        response = client_logged_in.post(url, {"caption": "x"})
        assert response.status_code == 422, name
        assert "photo-gallery" in response.content.decode()


def test_reorder_id_list_is_capped(client_logged_in, part, photo, settings):
    settings.HOARDWARE_PHOTO_MAX_PER_PART = 2
    order = ",".join(str(i) for i in range(1, 50))
    url = reverse("inventory:photo_reorder", args=[part.pk])
    assert client_logged_in.post(url, {"order": order}).status_code == 422


def test_duplicate_and_ninth_upload_rejected(client_logged_in, part, settings):
    url = f"/photos/part/{part.pk}/upload/"
    assert client_logged_in.post(url, {"image": png()}).status_code == 200
    assert client_logged_in.post(url, {"image": png()}).status_code == 422
    for i in range(1, settings.HOARDWARE_PHOTO_MAX_PER_PART):
        assert client_logged_in.post(url, {"image": distinct(i)}).status_code == 200
    assert client_logged_in.post(url, {"image": distinct(99)}).status_code == 422
    assert PartPhoto.objects.count() == settings.HOARDWARE_PHOTO_MAX_PER_PART


def test_read_only_actor_gets_403_and_writes_nothing(
    client_logged_in, part, photo, monkeypatch
):
    from audit import middleware

    real = middleware.ActorContext

    def read_only_ctx(**kw):
        return real(**{**kw, "read_only": True})

    monkeypatch.setattr(middleware, "ActorContext", read_only_ctx)
    events = AuditEvent.objects.count()
    for url in post_endpoints(part, photo):
        response = client_logged_in.post(
            url, {"image": png(), "caption": "x", "order": str(photo.pk)}
        )
        assert response.status_code == 403, url
    photo.refresh_from_db()
    assert photo.removed_at is None and photo.caption == ""
    assert PartPhoto.objects.count() == 1
    assert AuditEvent.objects.count() == events


def test_state_changes_persist_with_one_event_each(client_logged_in, part, photo):
    second = add(part, (200, 1, 1))
    events = AuditEvent.objects.count()

    def post(name, *args, **data):
        response = client_logged_in.post(reverse(f"inventory:{name}", args=args), data)
        assert response.status_code == 200
        assert response["HX-Trigger"] == "photos-changed"
        events_now = AuditEvent.objects.count()
        return events_now

    assert post("photo_primary", part.pk, second.pk) == events + 1
    assert PartPhoto.objects.get(pk=second.pk).is_primary
    assert not PartPhoto.objects.get(pk=photo.pk).is_primary
    assert post("photo_reorder", part.pk, order=f"{second.pk},{photo.pk}") == events + 2
    assert PartPhoto.objects.get(pk=second.pk).position == 0
    assert post("photo_caption", part.pk, photo.pk, caption="new") == events + 3
    assert PartPhoto.objects.get(pk=photo.pk).caption == "new"
    assert post("photo_remove", part.pk, second.pk) == events + 4
    assert PartPhoto.objects.get(pk=second.pk).removed_at is not None
    assert PartPhoto.objects.get(pk=photo.pk).is_primary


def test_bad_reorder_is_422(client_logged_in, part, photo):
    url = reverse("inventory:photo_reorder", args=[part.pk])
    assert client_logged_in.post(url, {"order": "abc"}).status_code == 422
    assert client_logged_in.post(url, {"order": "999"}).status_code == 422


def test_state_changes_require_post(client_logged_in, part, photo):
    for url in post_endpoints(part, photo):
        assert client_logged_in.get(url).status_code == 405
