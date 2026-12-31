"""Authenticated photo delivery and gallery actions (docs/PLAN.md 2.7, S19).

Files are only ever read through `default_storage`; there is no MEDIA_URL route.
"""

import io

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.contrib.staticfiles import finders
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.core.files.uploadhandler import FileUploadHandler, StopUpload
from django.db import IntegrityError, OperationalError, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils.cache import patch_vary_headers
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import condition, require_POST, require_safe

from accounts.models import ApiToken
from accounts.tokens import actor_for
from audit.context import use_actor
from inventory.forms_photos import CaptionForm, PhotoUploadForm
from inventory.models import PartPhoto, PartType
from inventory.photos import PhotoRejected
from inventory.services import photos as service
from mcp_endpoint.serializers import photo_dict

VARIANT_FIELD = {"full": "file", "thumb": "thumb"}
# Multipart framing and the caption field on top of the file itself.
UPLOAD_OVERHEAD = 64 * 1024
TOO_LARGE = "That file is too large."
PLACEHOLDER_ETAG = '"placeholder-v1"'


def _live_photo(pk: int) -> PartPhoto | None:
    return PartPhoto.objects.filter(pk=pk, removed_at__isnull=True).first()


def _etag(request, pk: int, variant: str = "full") -> str | None:
    photo = _live_photo(pk)
    return f'"{photo.sha256}-{variant}"' if photo else None


def _primary_photo(part_id: int) -> PartPhoto | None:
    return (
        PartPhoto.objects.filter(part_type_id=part_id, removed_at__isnull=True)
        .order_by("-is_primary", "position", "id")
        .first()
    )


def _part_thumb_etag(request, part_id: int) -> str:
    photo = _primary_photo(part_id)
    return f'"{photo.sha256}-thumb"' if photo else PLACEHOLDER_ETAG


def _image_response(photo: PartPhoto, variant: str, cache: str) -> FileResponse:
    name = getattr(photo, VARIANT_FIELD[variant]).name
    try:
        handle = default_storage.open(name, "rb")
    except OSError as exc:  # FileNotFoundError is an OSError
        raise Http404("Photo file is missing.") from exc
    response = FileResponse(handle, content_type="image/webp")
    response["Content-Disposition"] = "inline"
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = cache
    patch_vary_headers(response, ["Cookie"])
    return response


@require_safe
@condition(etag_func=_etag)
def serve(request, pk: int, variant: str = "full"):
    photo = _live_photo(pk)
    if photo is None:
        raise Http404("No such photo.")
    return _image_response(photo, variant, "private, max-age=86400")


def _placeholder() -> HttpResponse:
    path = finders.find("inventory/placeholder.svg")
    if path is None:
        raise Http404("Placeholder missing.")
    with open(path, "rb") as fh:
        response = HttpResponse(fh.read(), content_type="image/svg+xml")
    response["ETag"] = PLACEHOLDER_ETAG
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, max-age=60"
    patch_vary_headers(response, ["Cookie"])
    return response


@require_safe
@condition(etag_func=_part_thumb_etag)
def part_thumb(request, part_id: int):
    photo = _primary_photo(part_id)
    if photo is not None:
        try:
            # Stable URL whose content changes with the primary: always revalidate.
            return _image_response(photo, "thumb", "private, no-cache")
        except Http404:
            pass  # file lost from storage: show the placeholder instead of a broken image
    return _placeholder()


def _order_ids(photos: list[PartPhoto], index: int, step: int) -> str:
    """Comma-separated ids with the photo at `index` moved by `step`; "" at an edge."""
    target = index + step
    if not 0 <= target < len(photos):
        return ""
    ids = [p.pk for p in photos]
    ids[index], ids[target] = ids[target], ids[index]
    return ",".join(str(i) for i in ids)


def _gallery(
    request,
    part: PartType,
    *,
    status=200,
    message="",
    ok=False,
    trigger=False,
):
    photos = list(
        PartPhoto.objects.filter(part_type=part, removed_at__isnull=True).order_by(
            "position", "id"
        )
    )
    rows = [
        {
            "photo": p,
            "up": _order_ids(photos, i, -1),
            "down": _order_ids(photos, i, 1),
        }
        for i, p in enumerate(photos)
    ]
    response = render(
        request,
        "inventory/photos/_gallery.html",
        {
            "part": part,
            "rows": rows,
            "message": message,
            "ok": ok,
            "at_limit": len(photos) >= settings.HOARDWARE_PHOTO_MAX_PER_PART,
        },
        status=status,
    )
    if trigger:
        response["HX-Trigger"] = "photos-changed"
    return response


def _errors(form) -> str:
    return " ".join(e for errs in form.errors.values() for e in errs)


@require_safe
def gallery(request, part_id: int):
    return _gallery(request, get_object_or_404(PartType, pk=part_id))


_WRITE_ERRORS = (
    PermissionDenied,
    PhotoRejected,  # PhotoLimit and DuplicatePhoto included
    ValueError,
    ObjectDoesNotExist,
    IntegrityError,
    OSError,
    OperationalError,
)


def _failure(exc: Exception) -> tuple[int, str]:
    """Status and message for one of `_WRITE_ERRORS`."""
    match exc:
        case PermissionDenied():
            return 403, "This session is read-only."
        case PhotoRejected() | ValueError():
            return 422, str(exc)
        case ObjectDoesNotExist():  # photo removed in another tab mid-request
            return 422, "That photo no longer exists."
        case IntegrityError():
            return 422, "The photo could not be saved. Reload and try again."
        case OSError():  # storage write failed
            return 503, "The photo could not be stored. Try again in a moment."
        case _:
            return 503, "The database is busy. Try again in a moment."


def _apply(request, part: PartType, action, done: str):
    """Run a service call and return the refreshed gallery, mapping failures to messages."""
    try:
        action()
    except _WRITE_ERRORS as exc:
        status, message = _failure(exc)
        return _gallery(request, part, status=status, message=message)
    return _gallery(request, part, message=done, ok=True, trigger=True)


class _CappedMemoryHandler(FileUploadHandler):
    """Buffers one upload in memory and stops the parse once it passes the byte cap.

    It is the only handler, so nothing is ever spooled to a temp file, and it counts
    bytes itself so a missing or lying Content-Length cannot get past the cap.
    """

    def __init__(self, request=None):
        super().__init__(request)
        self.limit = settings.HOARDWARE_PHOTO_MAX_BYTES + UPLOAD_OVERHEAD
        self.total = 0
        self.exceeded = False
        self.buffer: io.BytesIO | None = None

    def new_file(self, *args, **kwargs):
        super().new_file(*args, **kwargs)
        self.buffer = io.BytesIO()

    def receive_data_chunk(self, raw_data, start):
        self.total += len(raw_data)
        if self.total > self.limit:
            self.exceeded = True
            raise StopUpload(connection_reset=True)
        self.buffer.write(raw_data)

    def file_complete(self, file_size):
        self.buffer.seek(0)
        return InMemoryUploadedFile(
            self.buffer,
            self.field_name,
            self.file_name,
            self.content_type,
            file_size,
            self.charset,
            self.content_type_extra,
        )


def _json_error(status: int, message: str) -> JsonResponse:
    return JsonResponse({"error": message}, status=status)


# For MCP clients, which have no session: the signed ticket is the only credential, so it
# and its token row are checked before the body is parsed.
@transaction.non_atomic_requests  # as `upload`
@login_not_required
@csrf_exempt  # NOSONAR python:S4502 - no cookie or session is read, only a signed header
@require_POST
def ticket_upload(request):
    try:
        part_id, token_id = service.read_upload_ticket(
            request.headers.get("X-Upload-Ticket", "")
        )
    except signing.BadSignature:  # SignatureExpired included
        return _json_error(401, "The upload ticket is missing, invalid or expired.")
    try:
        token = ApiToken.objects.select_related("user").filter(pk=token_id).first()
        actor = token and actor_for(token)
        if actor is None:
            return _json_error(401, "The token behind this ticket is no longer valid.")
        if actor.read_only:
            return _json_error(403, "This token is read-only.")
        part = PartType.objects.filter(pk=part_id).first()
        if part is None:
            return _json_error(404, "That part no longer exists.")
        handler = _CappedMemoryHandler(request)
        request.upload_handlers = [handler]
        form = PhotoUploadForm(request.POST, request.FILES)
        if handler.exceeded:
            return _json_error(422, TOO_LARGE)
        if not form.is_valid():
            return _json_error(422, _errors(form))
        with use_actor(actor):
            photo = service.add_photo(
                part, form.cleaned_data["image"], form.cleaned_data["caption"]
            )
    except _WRITE_ERRORS as exc:
        return _json_error(*_failure(exc))
    return JsonResponse(photo_dict(photo), status=201)


# CsrfViewMiddleware would read request.POST (parsing the whole body) before the view can
# swap the upload handlers, so `upload` is csrf_exempt and re-applies csrf_protect itself
# after the cap handler is installed (the pattern from Django's docs).
@transaction.non_atomic_requests  # processes and saves files before its transaction
@csrf_exempt
@require_POST
def upload(request, part_id: int):
    handler = _CappedMemoryHandler(request)
    request.upload_handlers = [handler]
    request._photo_cap_handler = handler
    return csrf_protect(_upload)(request, part_id)


def _upload(request, part_id: int):
    part = get_object_or_404(PartType, pk=part_id)
    form = PhotoUploadForm(request.POST, request.FILES)
    if request._photo_cap_handler.exceeded:
        return _gallery(request, part, status=422, message=TOO_LARGE)
    if not form.is_valid():
        return _gallery(request, part, status=422, message=_errors(form))
    data = form.cleaned_data
    return _apply(
        request,
        part,
        lambda: service.add_photo(part, data["image"], data["caption"]),
        "Photo added.",
    )


def _photo_action(request, part_id: int, pk: int, run, done: str):
    part = get_object_or_404(PartType, pk=part_id)
    photo = PartPhoto.objects.filter(
        pk=pk, part_type=part, removed_at__isnull=True
    ).first()
    if photo is None:  # stale page, e.g. removed in another tab: refresh it
        return _gallery(
            request, part, status=422, message="That photo no longer exists."
        )
    return _apply(request, part, lambda: run(photo), done)


@require_POST
def remove(request, part_id: int, pk: int):
    return _photo_action(request, part_id, pk, service.remove_photo, "Photo removed.")


@require_POST
def primary(request, part_id: int, pk: int):
    return _photo_action(
        request, part_id, pk, service.set_primary, "Primary photo changed."
    )


@require_POST
def caption(request, part_id: int, pk: int):
    form = CaptionForm(request.POST)
    if not form.is_valid():
        part = get_object_or_404(PartType, pk=part_id)
        return _gallery(request, part, status=422, message=_errors(form))
    return _photo_action(
        request,
        part_id,
        pk,
        lambda p: service.set_caption(p, form.cleaned_data["caption"]),
        "Caption saved.",
    )


@require_POST
def reorder(request, part_id: int):
    part = get_object_or_404(PartType, pk=part_id)
    try:
        ids = [int(i) for i in request.POST.get("order", "").split(",") if i]
    except ValueError:
        return _gallery(request, part, status=422, message="Invalid photo order.")
    if len(ids) > settings.HOARDWARE_PHOTO_MAX_PER_PART:
        return _gallery(request, part, status=422, message="Invalid photo order.")
    return _apply(request, part, lambda: service.reorder(part, ids), "Order saved.")
