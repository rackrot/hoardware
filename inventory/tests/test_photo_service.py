import io
import threading

import pytest
from django.core.exceptions import PermissionDenied
from django.core.files.storage import default_storage
from django.db import connections

from audit.context import ActorContext, use_actor
from audit.models import AuditChange, AuditEvent
from audit.recorder import AuditAction
from inventory.models import PartPhoto
from inventory.photos import PhotoRejected
from inventory.services import photos as service
from inventory.services.photos import DuplicatePhoto, PhotoLimit
from inventory.tests.factories import make_part
from inventory.tests.test_photo_processing import image_bytes

pytestmark = pytest.mark.django_db

READ_ONLY = ActorContext(1, "viewer", None, "", "web", True)


def upload(color=(10, 20, 30)):
    return io.BytesIO(image_bytes(color=color))


def stored_files() -> set[str]:
    if not default_storage.exists("photos"):
        return set()
    found = set()
    for shard in default_storage.listdir("photos")[0]:
        found |= {f"{shard}/{n}" for n in default_storage.listdir(f"photos/{shard}")[1]}
    return found


def distinct(i: int):
    return upload((i * 20 % 256, i * 7 % 256, i * 3 % 256))


def test_add_stores_files_row_and_audit_event() -> None:
    part = make_part()
    photo = service.add_photo(part, upload(), caption="front")

    assert default_storage.exists(photo.file.name)
    assert default_storage.exists(photo.thumb.name)
    assert photo.file.name.endswith(".webp")
    assert photo.caption == "front"
    event = AuditEvent.objects.get()
    assert event.action == "photo.add"
    change = event.changes.get()
    assert (change.op, change.model) == (AuditChange.Op.CREATE, "inventory.PartPhoto")


def test_first_photo_is_primary_second_is_not() -> None:
    part = make_part()
    first = service.add_photo(part, distinct(1))
    second = service.add_photo(part, distinct(2))
    assert first.is_primary and not second.is_primary
    assert (first.position, second.position) == (0, 1)


def test_photo_limit_leaves_no_stray_files(settings) -> None:
    settings.HOARDWARE_PHOTO_MAX_PER_PART = 8
    part = make_part()
    for i in range(8):
        service.add_photo(part, distinct(i))
    before = stored_files()
    with pytest.raises(PhotoLimit):
        service.add_photo(part, distinct(9))
    assert stored_files() == before
    assert part.photos.count() == 8


def test_duplicate_photo_leaves_no_stray_files() -> None:
    part = make_part()
    service.add_photo(part, upload())
    before = stored_files()
    with pytest.raises(DuplicatePhoto):
        service.add_photo(part, upload())
    assert stored_files() == before
    assert part.photos.count() == 1


def test_rejected_upload_writes_nothing() -> None:
    with pytest.raises(PhotoRejected):
        service.add_photo(make_part(), io.BytesIO(b"not an image"))
    assert stored_files() == set()
    assert not PartPhoto.objects.exists()


def test_failure_after_files_saved_deletes_them(monkeypatch) -> None:
    def boom(self, obj):
        raise RuntimeError("boom")

    monkeypatch.setattr(AuditAction, "created", boom)
    with pytest.raises(RuntimeError):
        service.add_photo(make_part(), upload())
    assert stored_files() == set()
    assert not PartPhoto.objects.exists()
    assert not AuditEvent.objects.exists()


def test_cleanup_failure_does_not_mask_original_error(monkeypatch) -> None:
    def boom(self, obj):
        raise RuntimeError("original")

    class FailingDelete:
        save = staticmethod(default_storage.save)

        @staticmethod
        def delete(name):
            raise OSError("cannot delete")

    monkeypatch.setattr(AuditAction, "created", boom)
    monkeypatch.setattr(service, "default_storage", FailingDelete)
    with pytest.raises(RuntimeError, match="original"):
        service.add_photo(make_part(), upload())


def test_remove_soft_deletes_promotes_and_keeps_files() -> None:
    part = make_part()
    first = service.add_photo(part, distinct(1))
    second = service.add_photo(part, distinct(2))
    files = stored_files()

    service.remove_photo(first)

    first.refresh_from_db()
    second.refresh_from_db()
    assert first.removed_at is not None and not first.is_primary
    assert second.is_primary
    assert stored_files() == files
    event = AuditEvent.objects.get(action="photo.remove")
    assert event.changes.count() == 2


def test_set_primary_moves_the_flag() -> None:
    part = make_part()
    first = service.add_photo(part, distinct(1))
    second = service.add_photo(part, distinct(2))
    service.set_primary(second)
    first.refresh_from_db()
    second.refresh_from_db()
    assert second.is_primary and not first.is_primary


def test_reorder_rewrites_positions_and_rejects_wrong_ids() -> None:
    part = make_part()
    a = service.add_photo(part, distinct(1))
    b = service.add_photo(part, distinct(2))
    c = service.add_photo(part, distinct(3))

    service.reorder(part, [c.pk, a.pk, b.pk])
    assert [p.pk for p in part.photos.order_by("position")] == [c.pk, a.pk, b.pk]
    assert [p.position for p in part.photos.order_by("position")] == [0, 1, 2]

    for bad in ([a.pk, b.pk], [a.pk, b.pk, c.pk, c.pk], [a.pk, b.pk, c.pk + 99]):
        with pytest.raises(ValueError, match="live photo ids"):
            service.reorder(part, bad)


def test_caption_edit_and_limit() -> None:
    photo = service.add_photo(make_part(), upload())
    service.set_caption(photo, "new")
    photo.refresh_from_db()
    assert photo.caption == "new"
    with pytest.raises(ValueError, match="200"):
        service.set_caption(photo, "x" * 201)


def test_read_only_actor_cannot_write_anything() -> None:
    part = make_part()
    photo = service.add_photo(part, upload())
    files = stored_files()
    events = AuditEvent.objects.count()

    with use_actor(READ_ONLY):
        with pytest.raises(PermissionDenied):
            service.add_photo(part, distinct(2))
        with pytest.raises(PermissionDenied):
            service.remove_photo(photo)
        with pytest.raises(PermissionDenied):
            service.set_primary(photo)
        with pytest.raises(PermissionDenied):
            service.set_caption(photo, "x")
        with pytest.raises(PermissionDenied):
            service.reorder(part, [photo.pk])

    assert stored_files() == files
    assert AuditEvent.objects.count() == events
    photo.refresh_from_db()
    assert photo.removed_at is None and photo.caption == ""


@pytest.mark.django_db(transaction=True)
def test_concurrent_eighth_photo_has_one_winner() -> None:
    part = make_part()
    for i in range(7):
        service.add_photo(part, distinct(i))
    barrier = threading.Barrier(2)
    results: list[object] = []

    def worker(i: int) -> None:
        try:
            data = distinct(100 + i)
            barrier.wait()
            results.append(service.add_photo(part, data))
        except Exception as exc:
            results.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(isinstance(r, PartPhoto) for r in results) == 1
    assert sum(isinstance(r, PhotoLimit) for r in results) == 1
    assert part.photos.count() == 8
    assert len(stored_files()) == 16
