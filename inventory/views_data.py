"""CSV import and export pages (PLAN S12).

An upload is validated and previewed without writing anything. A valid file is parked under
`settings.HOARDWARE_IMPORT_DIR` as `<uuid4>.csv`; the session remembers its id, sha256,
owner and expiry. Confirming consumes that entry and claims the file by an atomic rename,
so a second (even concurrent) confirm does nothing,
then re-checks everything and applies the file in one transaction (`csvio.apply_import`).
"""

import contextlib
import csv
import os
import re
import time
import uuid
from pathlib import Path

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.http import StreamingHttpResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_POST, require_safe

from inventory import csvio
from inventory.views_photos import UPLOAD_OVERHEAD, _CappedMemoryHandler

SESSION_KEY = "csv_import"
PREVIEW_TTL = 30 * 60
FILE_MAX_AGE = 60 * 60
PREVIEW_ROWS = 500
TOO_LARGE = "That file is too large."
NOT_PENDING = (
    "There is no pending import to confirm. It may already have been applied, "
    "or replaced by a newer upload. Upload the file again."
)
_FILE_NAME = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}\.(csv|applying)"
)

EXPORTS = {
    "parts": csvio.export_parts,
    "stock": csvio.export_stock,
    "locations": csvio.export_locations,
    "projects": csvio.export_project_lines,
}


class UploadForm(forms.Form):
    kind = forms.ChoiceField(
        choices=[("parts", "Parts (parts.csv)"), ("stock", "Stock (stock.csv)")]
    )
    file = forms.FileField()


class _Echo:
    def write(self, value: str) -> str:
        return value


@require_safe
def export(request, name: str):
    writer = csv.writer(_Echo())

    def chunks():
        yield b"\xef\xbb\xbf"  # UTF-8 BOM so spreadsheets read the encoding correctly
        for row in EXPORTS[name]():
            yield writer.writerow(row).encode()

    response = StreamingHttpResponse(chunks(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{name}.csv"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def _index(request, *, status: int = 200, message: str = ""):
    return render(
        request,
        "inventory/data/index.html",
        {
            "form": UploadForm(),
            "message": message,
            "max_mb": csvio.MAX_BYTES // 1024 // 1024,
            "max_rows": csvio.MAX_ROWS,
        },
        status=status,
    )


@require_safe
def index(request):
    return _index(request)


# --- preview store -----------------------------------------------------------------


def _import_dir() -> Path:
    directory = Path(settings.HOARDWARE_IMPORT_DIR)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def _preview_path(preview_id: str, suffix: str = "csv") -> Path:
    # Round-tripping through UUID leaves only hex digits and dashes: no path separators.
    return _import_dir() / f"{uuid.UUID(preview_id)}.{suffix}"


def _discard(preview_id: str) -> None:
    with contextlib.suppress(ValueError, OSError):
        _preview_path(preview_id).unlink(missing_ok=True)


def _purge_expired() -> None:
    cutoff = time.time() - FILE_MAX_AGE
    for entry in _import_dir().iterdir():
        try:
            if _FILE_NAME.fullmatch(entry.name) and entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
        except OSError:
            continue


def _store(request, kind: str, data: bytes, sha256: str) -> str:
    """Write the preview file and remember it in the session, replacing an older one."""
    _purge_expired()
    previous = request.session.get(SESSION_KEY)
    preview_id = str(uuid.uuid4())
    fd = os.open(_preview_path(preview_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    request.session[SESSION_KEY] = {
        "id": preview_id,
        "kind": kind,
        "sha256": sha256,
        "user_id": request.user.pk,
        "expires": time.time() + PREVIEW_TTL,
    }
    if previous:
        _discard(str(previous.get("id", "")))
    return preview_id


# --- import views ------------------------------------------------------------------


def _report(request, plan, *, status: int, applied: bool = False, preview_id: str = ""):
    rows = [
        r for i, r in enumerate(plan.rows) if r.status == "error" or i < PREVIEW_ROWS
    ]
    return render(
        request,
        "inventory/data/import.html",
        {
            "plan": plan,
            "counts": plan.counts,
            "rows": rows,
            "hidden_rows": len(plan.rows) - len(rows),
            "applied": applied,
            "preview_id": preview_id,
            "can_confirm": plan.ok and plan.changes > 0 and not applied,
        },
        status=status,
    )


def _form_errors(form: forms.Form) -> str:
    return " ".join(f"{e}" for errs in form.errors.values() for e in errs)


# CsrfViewMiddleware would parse the whole multipart body before the view can install the
# capped upload handler, so this view is csrf_exempt and applies csrf_protect itself after
# the handler is in place. The form carries the token in a hidden field, which the parser
# reads before the file part.
@csrf_exempt
@require_POST
def import_preview(request):
    handler = _CappedMemoryHandler(request)
    handler.limit = csvio.MAX_BYTES + UPLOAD_OVERHEAD
    request.upload_handlers = [handler]
    request._csv_cap_handler = handler
    return csrf_protect(_import_preview)(request)


def _import_preview(request):
    form = UploadForm(request.POST, request.FILES)
    if request._csv_cap_handler.exceeded:
        return _index(request, status=422, message=TOO_LARGE)
    if not form.is_valid():
        return _index(request, status=422, message=_form_errors(form))
    kind = form.cleaned_data["kind"]
    data = form.cleaned_data["file"].read()
    try:
        plan = csvio.plan_import(data, kind)
    except OperationalError:
        return _index(request, status=503, message="The database is busy. Try again.")
    if not (plan.ok and plan.changes):
        return _report(request, plan, status=200 if plan.ok else 422)
    try:
        preview_id = _store(request, kind, data, plan.sha256)
    except OSError:
        return _index(
            request, status=503, message="The preview could not be stored. Try again."
        )
    return _report(request, plan, status=200, preview_id=preview_id)


def _claim(preview_id: str) -> bytes | None:
    """Take the preview file for this request alone, or None if someone else already did.

    The rename is atomic, so of two confirms racing on the same session only one gets the
    file; the other sees FileNotFoundError.
    """
    pending_path = _preview_path(preview_id)
    claimed = _preview_path(preview_id, "applying")
    try:
        os.rename(pending_path, claimed)
    except FileNotFoundError:
        return None
    try:
        return claimed.read_bytes()
    finally:
        claimed.unlink(missing_ok=True)


def _load_pending(request, pending: dict) -> tuple[bytes | None, str]:
    """The previewed bytes if the session entry is still valid, else `(None, reason)`."""
    if pending.get("user_id") != request.user.pk:
        return None, NOT_PENDING
    if pending.get("expires", 0) < time.time():
        _discard(str(pending.get("id", "")))
        return None, "The preview expired. Upload the file again."
    try:
        data = _claim(str(pending["id"]))
    except KeyError, ValueError, OSError:
        return None, "The preview file is gone. Upload the file again."
    if data is None:
        return None, NOT_PENDING
    return data, ""


@require_POST
def import_confirm(request):
    pending = request.session.get(SESSION_KEY)
    if not pending or pending.get("id") != request.POST.get("preview"):
        return _index(request, status=422, message=NOT_PENDING)
    # Consume first: whatever happens next, the same preview cannot be confirmed again.
    del request.session[SESSION_KEY]
    data, reason = _load_pending(request, pending)
    if data is None:
        return _index(request, status=422, message=reason)
    try:
        plan = csvio.apply_import(
            data, pending["kind"], expected_sha256=pending["sha256"]
        )
    except csvio.ImportConflict as exc:
        failed = csvio.ImportPlan(pending["kind"], pending["sha256"], exc.errors)
        return _report(request, failed, status=422)
    except PermissionDenied:
        return _index(request, status=403, message="This session is read-only.")
    except OperationalError:
        return _index(
            request,
            status=503,
            message="The database is busy; nothing was imported. Upload the file again.",
        )
    return _report(request, plan, status=200, applied=True)
