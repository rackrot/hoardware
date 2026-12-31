"""Photo writes (docs/PLAN.md 2.7). Files go to `default_storage`, rows and audit in one transaction."""

import logging

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from audit.context import actor
from audit.recorder import audit_action
from inventory.models import PartPhoto, PartType
from inventory.photos import PhotoRejected, new_names, process

CAPTION_MAX = 200
UPLOAD_TICKET_MAX_AGE = 600
_TICKET_SALT = "hoardware.photo-upload"
logger = logging.getLogger(__name__)


class PhotoLimit(PhotoRejected):
    pass


class DuplicatePhoto(PhotoRejected):
    pass


def _live(part_id: int):
    return PartPhoto.objects.filter(part_type_id=part_id, removed_at__isnull=True)


def upload_ticket(part_id: int, token_id: int) -> str:
    """A signed, expiring permission for `token_id` to upload photos to one part."""
    return signing.dumps([part_id, token_id], salt=_TICKET_SALT)


def read_upload_ticket(ticket: str) -> tuple[int, int]:
    """(part id, token id), or `signing.BadSignature` if tampered with or expired."""
    part_id, token_id = signing.loads(
        ticket, salt=_TICKET_SALT, max_age=UPLOAD_TICKET_MAX_AGE
    )
    return part_id, token_id


def add_photo(part: PartType, upload, caption: str = "") -> PartPhoto:
    if len(caption) > CAPTION_MAX:
        raise ValueError(f"Caption is limited to {CAPTION_MAX} characters.")
    if actor().read_only:  # fail before any file is written
        raise PermissionDenied("This session is read-only.")
    processed = process(upload.read(settings.HOARDWARE_PHOTO_MAX_BYTES + 1))
    full_name, thumb_name = new_names()
    saved: list[str] = []
    try:
        saved.append(default_storage.save(full_name, ContentFile(processed.full)))
        saved.append(default_storage.save(thumb_name, ContentFile(processed.thumb)))
        with (
            transaction.atomic(),
            audit_action("photo.add", f"Add photo to {part}") as a,
        ):
            a.require_write()
            live = _live(part.pk)
            if live.count() >= settings.HOARDWARE_PHOTO_MAX_PER_PART:
                raise PhotoLimit("This part already has the maximum number of photos.")
            if live.filter(sha256=processed.sha256).exists():
                raise DuplicatePhoto("This photo was already added to the part.")
            last = live.aggregate(m=Max("position"))["m"]
            photo = PartPhoto.objects.create(
                part_type_id=part.pk,
                file=saved[0],
                thumb=saved[1],
                sha256=processed.sha256,
                bytes=len(processed.full),
                width=processed.width,
                height=processed.height,
                caption=caption,
                position=0 if last is None else last + 1,
                is_primary=not live.filter(is_primary=True).exists(),
            )
            a.created(photo)
    except Exception as exc:
        for name in saved:
            try:
                default_storage.delete(name)
            except Exception:
                logger.exception("Could not clean up photo file %s", name)
        if isinstance(exc, IntegrityError) and "sha256" in str(exc):
            raise DuplicatePhoto("This photo was already added to the part.") from exc
        raise
    return photo


def remove_photo(photo: PartPhoto) -> None:
    with transaction.atomic(), audit_action("photo.remove", f"Remove {photo}") as a:
        a.require_write()
        fresh = PartPhoto.objects.get(pk=photo.pk)
        if fresh.removed_at is not None:
            return
        a.track(fresh)
        was_primary = fresh.is_primary
        fresh.removed_at = timezone.now()
        fresh.is_primary = False
        fresh.save()
        if was_primary:
            nxt = _live(fresh.part_type_id).order_by("position", "id").first()
            if nxt is not None:
                a.track(nxt)
                nxt.is_primary = True
                nxt.save()


def set_primary(photo: PartPhoto) -> None:
    with (
        transaction.atomic(),
        audit_action("photo.set_primary", f"Set {photo} primary") as a,
    ):
        a.require_write()
        fresh = PartPhoto.objects.get(pk=photo.pk, removed_at__isnull=True)
        if fresh.is_primary:
            return
        current = _live(fresh.part_type_id).filter(is_primary=True).first()
        if current is not None:
            a.track(current)
            current.is_primary = False
            current.save()
        a.track(fresh)
        fresh.is_primary = True
        fresh.save()


def reorder(part: PartType, ordered_ids: list[int]) -> None:
    with (
        transaction.atomic(),
        audit_action("photo.reorder", f"Reorder photos of {part}") as a,
    ):
        a.require_write()
        photos = {p.pk: p for p in _live(part.pk)}
        if sorted(ordered_ids) != sorted(photos):
            raise ValueError("ordered_ids must be exactly the live photo ids.")
        for position, pk in enumerate(ordered_ids):
            p = photos[pk]
            if p.position != position:
                a.track(p)
                p.position = position
                p.save()


def set_caption(photo: PartPhoto, caption: str) -> None:
    if len(caption) > CAPTION_MAX:
        raise ValueError(f"Caption is limited to {CAPTION_MAX} characters.")
    with (
        transaction.atomic(),
        audit_action("photo.caption", f"Edit caption of {photo}") as a,
    ):
        a.require_write()
        fresh = PartPhoto.objects.get(pk=photo.pk)
        a.track(fresh)
        fresh.caption = caption
        fresh.save()
