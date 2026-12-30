"""Audit UI (PLAN S14): filterable event list, per-change before/after detail, POST-only undo.

Login is enforced by `LoginRequiredMiddleware`. An undo refusal never becomes a 500: the
detail page is shown again with the reason (409 conflict list, 403 read-only, 503 busy).
"""

import json
from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import OperationalError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django_htmx.http import HttpResponseClientRefresh

from audit.filters import AuditEventFilter
from audit.models import AuditChange, AuditEvent
from audit.undo import AlreadyUndone, UndoConflict, undo

PAGE_SIZE = 50


def _show(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def _change_rows(change: AuditChange) -> list[dict[str, str | bool | None]]:
    """One row per field with its before and after text. `update` changes hold only the
    changed fields; `create` has no before and `delete` no after."""
    before, after = change.before or {}, change.after or {}
    return [
        {
            "field": name,
            "before": _show(before.get(name)),
            "after": _show(after.get(name)),
            "has_before": name in before,
            "has_after": name in after,
        }
        for name in [*before, *(n for n in after if n not in before)]
    ]


def event_list(request: HttpRequest) -> HttpResponse:
    events = AuditEvent.objects.select_related("undone_by")
    filterset = AuditEventFilter(request.GET, queryset=events)
    page = Paginator(filterset.qs, PAGE_SIZE).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    context = {"filter": filterset, "page": page, "query": query.urlencode()}
    return render(request, "audit/list.html", context)


def _detail_page(
    request: HttpRequest,
    event: AuditEvent,
    conflicts: list[str] | None = None,
    status: int = 200,
) -> HttpResponse:
    changes = [
        {"change": change, "rows": _change_rows(change)}
        for change in event.changes.all()
    ]
    context = {
        "event": event,
        "changes": changes,
        "conflicts": conflicts or [],
    }
    return render(request, "audit/detail.html", context, status=status)


def event_detail(request: HttpRequest, pk: int) -> HttpResponse:
    event = get_object_or_404(
        AuditEvent.objects.select_related("undoes", "undone_by"), pk=pk
    )
    return _detail_page(request, event)


def _refused_toast(
    request: HttpRequest, event: AuditEvent, reason: str, status: int
) -> HttpResponse:
    """An undo from the toast was refused: say why there, with a link to the event."""
    context = {"event": event, "reason": reason}
    return render(request, "audit/_undo_refused.html", context, status=status)


@require_POST
def event_undo(request: HttpRequest, pk: int) -> HttpResponse:
    """Undo one event. From the toast (htmx) success reloads the page in place."""
    event = get_object_or_404(AuditEvent, pk=pk)
    try:
        undo_event = undo(event)
    except UndoConflict as exc:
        if request.htmx:
            return _refused_toast(request, event, "; ".join(exc.conflicts), 409)
        return _detail_page(request, event, conflicts=exc.conflicts, status=409)
    except AlreadyUndone:
        reason = "That change was already undone."
        if request.htmx:
            return _refused_toast(request, event, reason, 409)
        messages.warning(request, reason)
        return redirect("audit:detail", pk=event.pk)
    except PermissionDenied:
        reason = "This session is read-only, so it cannot undo changes."
        if request.htmx:
            return _refused_toast(request, event, reason, 403)
        messages.error(request, reason)
        return _detail_page(request, event, status=403)
    except OperationalError as exc:
        # "lock timeout" is PostgreSQL's wording, the other two SQLite's.
        if not any(w in str(exc).lower() for w in ("locked", "busy", "lock timeout")):
            raise
        reason = "The database is busy. Try again in a moment."
        if request.htmx:
            return _refused_toast(request, event, reason, 503)
        messages.error(request, reason)
        return _detail_page(request, event, status=503)
    messages.success(request, f"Undone: {event.summary or event.action}.")
    if request.htmx:
        return HttpResponseClientRefresh()
    return redirect("audit:detail", pk=undo_event.pk)
