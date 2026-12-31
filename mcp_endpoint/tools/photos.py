"""Photo tools. Image bytes never travel as tool arguments: an upload goes over plain HTTP
with a short-lived ticket (`inventory.views_photos.ticket_upload`)."""

import shlex
from datetime import timedelta
from typing import Annotated, Literal

from django.conf import settings
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image
from pydantic import Field

from audit.context import actor
from audit.recorder import audit_action
from inventory.models import PartPhoto, PartType
from inventory.services import photos
from inventory.views_photos import VARIANT_FIELD
from mcp_endpoint.serializers import photo_dict
from mcp_endpoint.tools.common import Id, get_row, tool

Caption = Annotated[str, Field(max_length=photos.CAPTION_MAX)]


def _live(part_id: int):
    return PartPhoto.objects.filter(part_type_id=part_id, removed_at__isnull=True)


def _live_photo(photo_id: int) -> PartPhoto:
    photo = PartPhoto.objects.filter(pk=photo_id, removed_at__isnull=True).first()
    if photo is None:
        raise ToolError(f"No photo with id {photo_id}.")
    return photo


def _gallery(part_id: int) -> dict:
    return {
        "part_id": part_id,
        "photos": [photo_dict(p) for p in _live(part_id).order_by("position", "id")],
    }


@tool(write=False)
def get_photo(photo_id: Id, size: Literal["thumb", "full"] = "thumb") -> Image:
    """Look at one part photo: returns the image itself (WebP).

    `photo_id` comes from get_part. `size` "thumb" (default) is small and enough to
    recognise the part; use "full" to read markings or other detail. Read only.
    """
    field = getattr(_live_photo(photo_id), VARIANT_FIELD[size])
    with default_storage.open(field.name, "rb") as handle:
        return Image(data=handle.read(), format="webp")


@tool(write=True)
def photo_upload_link(part_id: Id) -> dict:
    """Get a way to upload a photo of a part from a file. Changes nothing by itself: the
    photo is added when the file is sent, with the returned `command` (replace FILE with
    the image's path) or any HTTP client posting multipart field `image` (and optionally
    `caption`) to `url` with `headers`.

    The link works for 10 minutes, for this part only, and can be used for several photos,
    up to `free_slots`. Files must be JPEG, PNG or WebP of at most `max_bytes`; convert
    HEIC first. The reply to the upload is the new photo, or {"error": ...}. Needs a
    read-write token.
    """
    part = get_row(PartType, part_id, "part")
    if not settings.HOARDWARE_BASE_URL:
        raise ToolError("Photo upload needs HOARDWARE_BASE_URL set on the server.")
    url = settings.HOARDWARE_BASE_URL.rstrip("/") + reverse(
        "inventory:photo_ticket_upload"
    )
    ticket = photos.upload_ticket(part.pk, actor().token_id)
    expires = timezone.now() + timedelta(seconds=photos.UPLOAD_TICKET_MAX_AGE)
    header = f"X-Upload-Ticket: {ticket}"
    return {
        "url": url,
        "headers": {"X-Upload-Ticket": ticket},
        "command": shlex.join(["curl", "-H", header, "-F", 'image=@"FILE"', url]),
        "expires_at": expires.isoformat(),
        "max_bytes": settings.HOARDWARE_PHOTO_MAX_BYTES,
        "formats": ["JPEG", "PNG", "WebP"],
        "free_slots": max(
            0, settings.HOARDWARE_PHOTO_MAX_PER_PART - _live(part.pk).count()
        ),
    }


@tool(write=True)
def update_photo(
    photo_id: Id,
    caption: Caption | None = None,
    make_primary: bool = False,
    remove: bool = False,
) -> dict:
    """Change or remove one part photo. Writes data; stock is unchanged.

    `caption` replaces the caption ("" clears it); `make_primary` makes it the part's main
    picture. `remove` takes the photo off the part and cannot be combined with the other
    two. Returns the part's remaining photos. One audit event, which a person can undo in
    the web audit log.
    """
    photo = _live_photo(photo_id)
    if remove and (caption is not None or make_primary):
        raise ToolError("remove cannot be combined with caption or make_primary.")
    action, verb = ("remove", "Remove") if remove else ("update", "Update")
    with audit_action(f"photo.{action}", f"{verb} {photo}") as a:
        a.require_write()
        if remove:
            photos.remove_photo(photo)
        # Primary first: undo replays in reverse, and must demote before promoting.
        if make_primary:
            photos.set_primary(photo)
        if caption is not None:
            photos.set_caption(photo, caption)
    return _gallery(photo.part_type_id)


@tool(write=True)
def reorder_photos(part_id: Id, photo_ids: list[Id]) -> dict:
    """Set the order of a part's photos. Writes data.

    `photo_ids` is every photo of the part (see get_part), each once, in the new order.
    This does not change which one is primary (see update_photo).
    """
    part = get_row(PartType, part_id, "part")
    try:
        photos.reorder(part, photo_ids)
    except ValueError:
        raise ToolError(
            "photo_ids must be exactly the part's photo ids (see get_part)."
        ) from None
    return _gallery(part.pk)
