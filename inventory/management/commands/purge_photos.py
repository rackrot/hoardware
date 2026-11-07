"""Hard-delete photos soft-removed more than N days ago, and unreferenced old files."""

import datetime

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from inventory.models import PartPhoto

ROOT = "photos"


def _walk(path: str):
    dirs, files = default_storage.listdir(path)
    for name in files:
        yield f"{path}/{name}"
    for sub in dirs:
        yield from _walk(f"{path}/{sub}")


class Command(BaseCommand):
    help = "Delete photos removed more than --days ago and unreferenced files older than that."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--days", type=int, default=settings.HOARDWARE_PHOTO_PURGE_DAYS
        )
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, days: int, dry_run: bool, **options) -> None:
        if days < 1:
            raise CommandError("--days must be at least 1.")
        cutoff = timezone.now() - datetime.timedelta(days=days)
        old_rows = list(PartPhoto.objects.filter(removed_at__lt=cutoff))
        skipped: list[PartPhoto] = []
        for photo in old_rows:
            if dry_run:
                self.stdout.write(f"row {photo.pk}: {photo.file.name}")
                continue
            with transaction.atomic():
                # Re-check: the removal may have been undone since the list was read.
                current = (
                    PartPhoto.objects.select_for_update()
                    .filter(pk=photo.pk, removed_at__lt=cutoff)
                    .first()
                )
                if current is None:
                    skipped.append(photo)
                    continue
                default_storage.delete(current.file.name)
                default_storage.delete(current.thumb.name)
                current.delete()

        referenced = {
            name
            for row in PartPhoto.objects.values_list("file", "thumb")
            for name in row
        }
        orphans = 0
        if default_storage.exists(ROOT):
            for name in _walk(ROOT):
                if (
                    name in referenced
                    or default_storage.get_modified_time(name) >= cutoff
                ):
                    continue
                orphans += 1
                if dry_run:
                    self.stdout.write(f"file {name}")
                else:
                    default_storage.delete(name)

        verb = "Would delete" if dry_run else "Deleted"
        self.stdout.write(
            f"{verb} {len(old_rows) - len(skipped)} photo rows and {orphans} orphan files."
        )
