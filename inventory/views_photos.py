"""Authenticated photo delivery and gallery actions (docs/PLAN.md 2.7, S19).

Files are only ever read through `default_storage`; there is no MEDIA_URL route.
"""

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.exceptions import PermissionDenied
from django.core.files.storage import default_storage
from django.db import OperationalError
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.cache import patch_vary_headers
from django.views.decorators.http import condition, require_GET, require_POST

from inventory.forms_photos import CaptionForm, PhotoUploadForm
from inventory.models import PartPhoto, PartType
from inventory.photos import PhotoRejected
from inventory.services import photos as service

VARIANT_FIELD = {"full": "file", "thumb": "thumb"}
# Multipart framing and the caption field on top of the file itself.
UPLOAD_OVERHEAD = 64 * 1024


def _live_photo(pk: int) -> PartPhoto | None:
    return PartPhoto.objects.filter(pk=pk, removed_at__isnull=True).first()


def _etag(request, pk: int, variant: str = "full") -> str | None:
    photo = _live_photo(pk)
    return f"{photo.sha256}-{variant}" if photo else None


def _image_response(photo: PartPhoto, variant: str) -> FileResponse:
    name = getattr(photo, VARIANT_FIELD[variant]).name
    try:
        handle = default_storage.open(name, "rb")
    except OSError as exc:  # FileNotFoundError is an OSError
        raise Http404("Photo file is missing.") from exc
    response = FileResponse(handle, content_type="image/webp")
    response["Content-Disposition"] = "inline"
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, max-age=86400"
    patch_vary_headers(response, ["Cookie"])
    return response


@require_GET
@condition(etag_func=_etag)
def serve(request, pk: int, variant: str = "full"):
    photo = _live_photo(pk)
    if photo is None:
        raise Http404("No such photo.")
    return _image_response(photo, variant)


def _placeholder() -> HttpResponse:
    path = finders.find("inventory/placeholder.svg")
    if path is None:
        raise Http404("Placeholder missing.")
    with open(path, "rb") as fh:
        response = HttpResponse(fh.read(), content_type="image/svg+xml")
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, max-age=60"
    patch_vary_headers(response, ["Cookie"])
    return response


@require_GET
def part_thumb(request, part_id: int):
    photo = (
        PartPhoto.objects.filter(
            part_type_id=part_id, removed_at__isnull=True, is_primary=True
        )
        .order_by("position", "id")
        .first()
    )
    if photo is not None:
        try:
            return _image_response(photo, "thumb")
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
    request, part: PartType, *, status=200, message="", form=None, trigger=False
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
            "form": form or PhotoUploadForm(),
            "message": message,
            "at_limit": len(photos) >= settings.HOARDWARE_PHOTO_MAX_PER_PART,
        },
        status=status,
    )
    if trigger:
        response["HX-Trigger"] = "photos-changed"
    return response


def _errors(form) -> str:
    return " ".join(e for errs in form.errors.values() for e in errs)


@require_GET
def gallery(request, part_id: int):
    return _gallery(request, get_object_or_404(PartType, pk=part_id))


def _apply(request, part: PartType, action):
    """Run a service call and return the refreshed gallery, mapping failures to messages."""
    try:
        action()
    except PermissionDenied:
        return _gallery(request, part, status=403, message="This session is read-only.")
    except (PhotoRejected, ValueError) as exc:  # PhotoLimit and DuplicatePhoto included
        return _gallery(request, part, status=422, message=str(exc))
    except OperationalError:
        return _gallery(
            request,
            part,
            status=503,
            message="The database is busy. Try again in a moment.",
        )
    return _gallery(request, part, trigger=True)


@require_POST
def upload(request, part_id: int):
    part = get_object_or_404(PartType, pk=part_id)
    # Refuse oversized bodies from the header before Django parses the multipart stream.
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > settings.HOARDWARE_PHOTO_MAX_BYTES + UPLOAD_OVERHEAD:
        return _gallery(request, part, status=422, message="That file is too large.")
    form = PhotoUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return _gallery(request, part, status=422, message=_errors(form))
    data = form.cleaned_data
    return _apply(
        request, part, lambda: service.add_photo(part, data["image"], data["caption"])
    )


def _part_photo(part_id: int, pk: int) -> tuple[PartType, PartPhoto]:
    part = get_object_or_404(PartType, pk=part_id)
    photo = get_object_or_404(PartPhoto, pk=pk, part_type=part, removed_at__isnull=True)
    return part, photo


@require_POST
def remove(request, part_id: int, pk: int):
    part, photo = _part_photo(part_id, pk)
    return _apply(request, part, lambda: service.remove_photo(photo))


@require_POST
def primary(request, part_id: int, pk: int):
    part, photo = _part_photo(part_id, pk)
    return _apply(request, part, lambda: service.set_primary(photo))


@require_POST
def caption(request, part_id: int, pk: int):
    part, photo = _part_photo(part_id, pk)
    form = CaptionForm(request.POST)
    if not form.is_valid():
        return _gallery(request, part, status=422, message=_errors(form))
    return _apply(
        request, part, lambda: service.set_caption(photo, form.cleaned_data["caption"])
    )


@require_POST
def reorder(request, part_id: int):
    part = get_object_or_404(PartType, pk=part_id)
    try:
        ids = [int(i) for i in request.POST.get("order", "").split(",") if i]
    except ValueError:
        return _gallery(request, part, status=422, message="Invalid photo order.")
    return _apply(request, part, lambda: service.reorder(part, ids))
