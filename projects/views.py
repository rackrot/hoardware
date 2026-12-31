"""Projects UI. Views read models and call `projects.services`; they never write models.

Service refusals (`ProjectError`, `ShortfallError`, `InsufficientStock`) become messages,
never a 500. BOM actions answer an htmx request with the BOM partial plus an aria-live
notice, and a plain POST with a redirect, so everything works without JavaScript.
"""

from collections import Counter
from dataclasses import dataclass

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from audit.recorder import audit_action
from inventory.forms_catalog import kept_unit
from inventory.labels import location_paths, unit_codes
from inventory.models import PartType
from inventory.services.stock import InsufficientStock
from inventory.units import format_amount, format_quantity
from projects.forms import HoldForm, LineForm, NewProjectForm, ProjectForm
from projects.models import Project
from projects.services import availability, reservations
from projects.services import projects as project_service
from projects.services.projects import ProjectError, ShortfallError

Status = Project.Status
OPEN_STATUSES = (Status.PLANNED, Status.ACTIVE)
CONFIRM_STATUSES = (Status.DONE, Status.CANCELLED)
SERVICE_ERRORS = (ProjectError, InsufficientStock)  # ShortfallError is a ProjectError


@dataclass(frozen=True)
class BomRow:
    part: PartType
    quantity: str
    consumed: str
    held: str
    available: str
    shortfall: str
    state: str  # "held", "available", "short" or "elsewhere"; "" once closed
    can_reserve: bool
    reserve_amount: str  # set only when free stock covers just part of what is left
    can_release: bool


@dataclass(frozen=True)
class ProjectCard:
    project: Project
    lines: int
    summary: dict | None  # None once the project is closed


def _is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def _bom_rows(
    project: Project, statuses: list[availability.LineStatus]
) -> list[BomRow]:
    rows = []
    for status in statuses:
        line, part, unit = status.line, status.part, status.part.unit
        to_hold = status.needed - status.held
        can_reserve = (
            project.status in OPEN_STATUSES and to_hold > 0 and status.available > 0
        )
        if project.status not in OPEN_STATUSES:
            state = ""
        elif to_hold <= 0:
            state = "held"
        elif status.shortfall == 0:
            state = "available"
        elif part.on_hand >= status.needed:
            state = "elsewhere"  # enough exists, but other projects hold it
        else:
            state = "short"
        rows.append(
            BomRow(
                part=part,
                quantity=format_quantity(line.quantity, unit),
                consumed=format_quantity(line.consumed, unit),
                held=format_quantity(status.held, unit),
                available=format_quantity(max(status.available, 0), unit),
                shortfall=format_quantity(status.shortfall, unit),
                state=state,
                can_reserve=can_reserve,
                reserve_amount=(
                    format_quantity(status.available, unit)
                    if can_reserve and status.available < to_hold
                    else ""
                ),
                can_release=status.held > 0,
            )
        )
    return rows


def _summary(rows: list[BomRow]) -> dict:
    states = Counter(r.state for r in rows)
    return {
        "lines": len(rows),
        "covered": states["held"] + states["available"],
        "held": states["held"],
        "available": states["available"],
        "elsewhere": states["elsewhere"],
        "short": states["short"],
    }


def _bom_context(project: Project, **extra) -> dict:
    rows = _bom_rows(project, availability.check(project))
    return {
        "project": project,
        "rows": rows,
        "summary": _summary(rows),
        "editable": project.status in OPEN_STATUSES,
        **extra,
    }


def _after_action(
    request: HttpRequest,
    project: Project,
    notice: str,
    level: str = "success",
    *,
    toast: bool = False,
    event_id: int | None = None,
) -> HttpResponse:
    """htmx: re-render the BOM with the notice in the live region, or in the toast for a
    stock change. Plain: flash and redirect."""
    if _is_htmx(request):
        context = _bom_context(
            project,
            notice=notice,
            level=level,
            oob=True,
            toast=toast,
            event_id=event_id,
        )
        return render(request, "projects/_bom.html", context)
    messages.add_message(
        request,
        getattr(messages, level.upper()),
        notice,
        extra_tags=str(event_id or ("toast" if toast else "")),
    )
    return redirect("projects:detail", pk=project.pk)


@require_GET
def project_list(request: HttpRequest) -> HttpResponse:
    status = request.GET.get("status", "")
    projects = Project.objects.all()
    if status in Project.Status.values:
        projects = projects.filter(status=status)
    else:
        status = ""
    statuses = availability.check_many(projects)
    cards = []
    for project in projects:
        rows = _bom_rows(project, statuses[project.pk])
        summary = _summary(rows) if project.status in OPEN_STATUSES else None
        cards.append(ProjectCard(project, len(rows), summary))
    context = {
        "projects": projects,
        "cards": cards,
        "status": status,
        "statuses": Project.Status,
    }
    return render(request, "projects/list.html", context)


@require_http_methods(["GET", "POST"])
def project_create(request: HttpRequest) -> HttpResponse:
    form = NewProjectForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            project = project_service.create_project(
                form.cleaned_data["name"],
                [],
                description=form.cleaned_data["description"],
                status=form.cleaned_data["status"],
            )
        except SERVICE_ERRORS as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"Created {project.name}.")
            return redirect("projects:detail", pk=project.pk)
    return render(request, "projects/form.html", {"form": form, "project": None})


@require_http_methods(["GET", "POST"])
def project_edit(request: HttpRequest, pk: int) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    initial = {"name": project.name, "description": project.description}
    form = ProjectForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            project_service.update_project(
                project, form.cleaned_data["name"], form.cleaned_data["description"]
            )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        except SERVICE_ERRORS as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Project saved.")
            return redirect("projects:detail", pk=project.pk)
    return render(request, "projects/form.html", {"form": form, "project": project})


@require_GET
def project_detail(request: HttpRequest, pk: int) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    taken = list(
        project.checkouts.filter(returned_at=None).select_related(
            "stock_item__part_type", "stock_item__location"
        )
    )
    homes = location_paths([c.stock_item.location for c in taken])
    codes = {}
    for part in {c.stock_item.part_type for c in taken}:
        if part.tracked_individually:
            codes |= unit_codes(part.stock_items.all())
    tools_out = [
        (
            c,
            format_amount(c.quantity, c.stock_item.part_type.unit),
            homes[c.stock_item.location_id]
            + (f" [{code}]" if (code := codes.get(c.stock_item_id)) else ""),
        )
        for c in taken
    ]
    context = _bom_context(project, tools_out=tools_out)
    return render(request, "projects/detail.html", context)


@require_GET
def part_search(request: HttpRequest) -> HttpResponse:
    """Option fragments for the BOM part picker."""
    query = request.GET.get("q", "").strip()
    parts = PartType.objects.filter(is_tool=False).order_by("name", "id")
    if query:
        parts = parts.filter(name__icontains=query)
    parts = list(parts[:25])
    unit = parts[0].unit if parts else None
    context = {
        "parts": parts,
        "unit": unit,
        "selected": kept_unit(request.GET, "quantity_unit", unit),
    }
    return render(request, "projects/_part_options.html", context)


@require_POST
def line_set(request: HttpRequest, pk: int) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    form = LineForm(project, request.POST)
    if not form.is_valid():
        errors = "; ".join(f"{k}: {' '.join(v)}" for k, v in form.errors.items())
        return _after_action(request, project, errors, "error")
    part = form.cleaned_data["part"]
    try:
        project_service.set_line(project, part, form.cleaned_data["quantity"])
    except SERVICE_ERRORS as exc:
        return _after_action(request, project, str(exc), "error")
    return _after_action(request, project, f"Saved {part.name}.")


@require_POST
def line_remove(request: HttpRequest, pk: int, part_id: int) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    part = get_object_or_404(PartType, pk=part_id)
    try:
        project_service.remove_line(project, part)
    except SERVICE_ERRORS as exc:
        return _after_action(request, project, str(exc), "error")
    return _after_action(request, project, f"Removed {part.name}.")


def _hold_action(request: HttpRequest, pk: int, action, verb: str) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    form = HoldForm(request.POST)
    if not form.is_valid():
        errors = "; ".join(f"{k}: {' '.join(v)}" for k, v in form.errors.items())
        return _after_action(request, project, errors, "error")
    part = form.cleaned_data["part"]
    quantity = form.cleaned_data["quantity"] if part else None
    if isinstance(quantity, str):  # blank: let the service decide how much
        quantity = None
    try:
        with transaction.atomic(), audit_action(f"project.{verb}") as a:
            changed = action(project, part, quantity)
    except SERVICE_ERRORS as exc:
        return _after_action(request, project, str(exc), "error")
    if not changed:
        return _after_action(
            request, project, f"Nothing to {verb}.", "info", toast=True
        )
    notice = f"{a.summary}."
    return _after_action(request, project, notice, toast=True, event_id=a.event_id)


@require_POST
def reserve_stock(request: HttpRequest, pk: int) -> HttpResponse:
    return _hold_action(request, pk, reservations.reserve, "reserve")


@require_POST
def release_stock(request: HttpRequest, pk: int) -> HttpResponse:
    return _hold_action(request, pk, reservations.release, "release")


def _confirm_context(project: Project, new_status: str, **extra) -> dict:
    shortfalls = []
    if new_status == Status.DONE:
        shortfalls = [
            (s.part, format_quantity(s.shortfall, s.part.unit))
            for s in availability.check(project)
            if s.shortfall
        ]
    return {
        "project": project,
        "new_status": new_status,
        "shortfalls": shortfalls,
        **extra,
    }


@require_http_methods(["GET", "POST"])
def status_change(request: HttpRequest, pk: int, new_status: str) -> HttpResponse:
    """Planned and Active apply on POST. Done and Cancelled show a confirm page on GET and
    apply on POST; a short Done re-shows it with the shortfall and an explicit
    'consume what is available' button (`allow_partial`)."""
    if new_status not in Project.Status.values:
        raise Http404
    project = get_object_or_404(Project, pk=pk)
    needs_confirm = new_status in CONFIRM_STATUSES
    if request.method == "GET":
        if project.status not in OPEN_STATUSES:
            messages.error(request, f"A {project.status} project cannot be changed.")
            return redirect("projects:detail", pk=project.pk)
        if not needs_confirm:
            return redirect("projects:detail", pk=project.pk)
        context = _confirm_context(project, new_status)
        return render(request, "projects/confirm.html", context)
    try:
        project_service.set_status(
            project, new_status, allow_partial=request.POST.get("allow_partial") == "1"
        )
    except ShortfallError as exc:
        context = _confirm_context(
            project, new_status, shortfalls=_shortfalls(exc), blocked=True
        )
        return render(request, "projects/confirm.html", context, status=409)
    except SERVICE_ERRORS as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Project is now {new_status}.")
    return redirect("projects:detail", pk=project.pk)


def _shortfalls(exc: ShortfallError) -> list[tuple[PartType, str]]:
    return [
        (part, format_quantity(missing, part.unit)) for part, missing in exc.shortfalls
    ]
