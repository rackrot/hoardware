import datetime
import os
import time

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import CommandError, call_command
from django.db import transaction
from django.utils import timezone

from inventory.management.commands import purge_photos as purge_module
from inventory.models import PartPhoto
from inventory.tests.factories import make_part, make_photo

pytestmark = pytest.mark.django_db


def stored_photo(part, days_removed: int | None = None, **kwargs) -> PartPhoto:
    photo = make_photo(part, **kwargs)
    default_storage.save(photo.file.name, ContentFile(b"f"))
    default_storage.save(photo.thumb.name, ContentFile(b"t"))
    if days_removed is not None:
        photo.removed_at = timezone.now() - datetime.timedelta(days=days_removed)
        photo.save()
    return photo


def age(name: str, days: int) -> None:
    path = default_storage.path(name)
    old = time.time() - days * 86400
    os.utime(path, (old, old))


def test_old_removed_rows_are_deleted_with_files_recent_kept() -> None:
    part = make_part()
    old = stored_photo(part, days_removed=31)
    recent = stored_photo(part, days_removed=1)

    call_command("purge_photos")

    assert not PartPhoto.objects.filter(pk=old.pk).exists()
    assert not default_storage.exists(old.file.name)
    assert not default_storage.exists(old.thumb.name)
    assert PartPhoto.objects.filter(pk=recent.pk).exists()
    assert default_storage.exists(recent.file.name)


def test_unreferenced_files_respect_the_cutoff() -> None:
    default_storage.save("photos/ab/old.webp", ContentFile(b"x"))
    default_storage.save("photos/ab/fresh.webp", ContentFile(b"x"))
    age("photos/ab/old.webp", 31)

    call_command("purge_photos")

    assert not default_storage.exists("photos/ab/old.webp")
    assert default_storage.exists("photos/ab/fresh.webp")


def test_dry_run_deletes_nothing() -> None:
    old = stored_photo(make_part(), days_removed=31)
    default_storage.save("photos/ab/orphan.webp", ContentFile(b"x"))
    age("photos/ab/orphan.webp", 31)

    call_command("purge_photos", "--dry-run")

    assert PartPhoto.objects.filter(pk=old.pk).exists()
    assert default_storage.exists(old.file.name)
    assert default_storage.exists("photos/ab/orphan.webp")


def test_live_and_recently_removed_files_are_never_touched() -> None:
    part = make_part()
    live = stored_photo(part)
    for name in (live.file.name, live.thumb.name):
        age(name, 400)

    call_command("purge_photos")

    assert PartPhoto.objects.filter(pk=live.pk).exists()
    assert default_storage.exists(live.file.name)
    assert default_storage.exists(live.thumb.name)


def test_days_option_overrides_default() -> None:
    photo = stored_photo(make_part(), days_removed=5)
    call_command("purge_photos", "--days", "3")
    assert not PartPhoto.objects.filter(pk=photo.pk).exists()


@pytest.mark.parametrize("days", ["0", "-5"])
def test_days_below_one_is_rejected(days) -> None:
    photo = stored_photo(make_part(), days_removed=400)
    with pytest.raises(CommandError):
        call_command("purge_photos", "--days", days)
    assert PartPhoto.objects.filter(pk=photo.pk).exists()


def test_row_undone_during_purge_is_not_deleted(monkeypatch) -> None:
    photo = stored_photo(make_part(), days_removed=31)
    real_atomic = transaction.atomic

    def undo_then_atomic(*args, **kwargs):
        PartPhoto.objects.filter(pk=photo.pk).update(removed_at=None)
        return real_atomic(*args, **kwargs)

    monkeypatch.setattr(purge_module.transaction, "atomic", undo_then_atomic)
    call_command("purge_photos")

    assert PartPhoto.objects.filter(pk=photo.pk, removed_at=None).exists()
    assert default_storage.exists(photo.file.name)
