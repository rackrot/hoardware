"""Photo tools. Image bytes never travel as tool arguments: an upload goes over plain HTTP
with a short-lived ticket (`inventory.views_photos.ticket_upload`)."""

import io
import shlex
import time
from datetime import timedelta
from typing import Annotated, Literal

import httpx2
from django.conf import settings
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone
from httpx_secure import SSRFProtectionError, httpx_ssrf_protection
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image
from pydantic import Field

from audit.context import actor
from audit.recorder import audit_action
from inventory.models import PartPhoto, PartType
from inventory.photos import PhotoRejected
from inventory.services import photos
from inventory.views_photos import VARIANT_FIELD
from mcp_endpoint.serializers import photo_dict
from mcp_endpoint.tools.common import Id, get_row, tool

Caption = Annotated[str, Field(max_length=photos.CAPTION_MAX)]
# Seconds: for each network operation, and for reading the whole image.
_FETCH_TIMEOUT = 10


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


def _download(url: str) -> bytes:
    """The body at `url`, from public addresses only and at most the photo size limit."""
    limit = settings.HOARDWARE_PHOTO_MAX_BYTES
    deadline = time.monotonic() + _FETCH_TIMEOUT
    # No proxies from the environment: they would bypass the address check.
    with httpx2.Client(
        trust_env=False,
        timeout=_FETCH_TIMEOUT,
        headers={"Accept-Encoding": "identity"},
    ) as client:
        httpx_ssrf_protection(client)
        request = client.build_request("GET", url)
        # Redirects by hand: the client's own following reads each redirect body whole.
        for _ in range(client.max_redirects + 1):
            if time.monotonic() > deadline:  # a chain of slow redirects
                raise ToolError("The download took too long.")
            if request.url.scheme not in ("http", "https"):
                raise ToolError("The address must start with http:// or https://.")
            response = client.send(request, stream=True)
            try:
                if response.next_request is not None:
                    request = response.next_request
                    continue
                if response.status_code != 200:
                    raise ToolError(f"The server answered {response.status_code}.")
                data = bytearray()
                # Raw bytes, so a compressed body cannot expand in memory.
                for chunk in response.iter_raw():
                    data += chunk
                    if len(data) > limit:
                        raise ToolError(f"The image is larger than {limit} bytes.")
                    if time.monotonic() > deadline:
                        raise ToolError("The download took too long.")
                return bytes(data)
            finally:
                response.close()
        raise ToolError("The address redirects too many times.")


@tool(write=True, atomic=False)  # no write lock while downloading
def add_photo_from_url(part_id: Id, url: str, caption: Caption = "") -> dict:
    """Add a photo of a part from a public web address. Writes data; stock is unchanged.

    `url` must be the image itself (JPEG, PNG or WebP), not a product page that shows
    it. Only public internet addresses can be fetched; for a local file or an image on
    the home network, use photo_upload_link. Returns the new photo. One audit event.
    """
    part = get_row(PartType, part_id, "part")
    # The library errors name the URL or address, so none of their text is passed on.
    try:
        data = _download(url)
    except SSRFProtectionError:
        raise ToolError("That address is not on the public internet.") from None
    except httpx2.HTTPError, httpx2.InvalidURL, ValueError:
        raise ToolError("Could not download from that address.") from None
    try:
        photo = photos.add_photo(part, io.BytesIO(data), caption)
    except PhotoRejected as exc:
        raise ToolError(str(exc)) from None
    return photo_dict(photo)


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
