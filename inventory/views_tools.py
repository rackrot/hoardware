"""The Tools page, maintenance jobs, take-outs and kit contents. A tool's own page is the part page
(`views_catalog.part_detail`), with its take-outs, condition and contents."""

from collections.abc import Callable

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from audit.recorder import audit_action
from inventory.forms_catalog import SERVICE_ERRORS
from inventory.forms_tools import (
    DoneForm,
    JobForm,
    SupplyFormSet,
    chosen_supplies,
    supply_initial,
)
from inventory.jobs_page import due_jobs
from inventory.labels import location_paths, unit_codes, unit_names
from inventory.models import Checkout, MaintenanceTask, PartType, StockItem
from inventory.services import tools
from inventory.tool_page import ToolPage, whereabouts
from inventory.views_catalog import (
    PAGE_SIZE,
    _place,
    _stock_response,
    busy_503,
    part_row,
)


@busy_503
def tool_list(request: HttpRequest) -> HttpResponse:
    # An emptied individual row stays: it is still that tool's home.
    stocked = StockItem.objects.exclude(quantity=0, is_instance=False).select_related(
        "location"
    )
    parts = (
        PartType.objects.filter(is_tool=True)
        .select_related("category")
        .prefetch_related(
            "photos",
            Prefetch("stock_items", stocked.order_by("-quantity", "id"), "stocked"),
        )
    )
    page = Paginator(parts, PAGE_SIZE).get_page(request.GET.get("page"))
    paths = location_paths(
        [item.location for p in page.object_list for item in p.stocked]
    )
    codes = {}
    for part in page.object_list:
        if part.tracked_individually:
            codes |= unit_codes(part.stocked)
    due = due_jobs(list(page.object_list), codes)
    state = whereabouts(list(page.object_list), codes)
    rows = [
        part_row(p)
        | state[p.pk]
        | {"place": _place(p, paths), "due": due.get(p.pk, [])}
        for p in page.object_list
    ]
    return render(request, "inventory/tools/list.html", {"page": page, "rows": rows})


def _job(pk: int) -> MaintenanceTask:
    return get_object_or_404(
        MaintenanceTask.objects.select_related("stock_item__part_type"), pk=pk
    )


def _toast(request: HttpRequest, text: str, event_id: int | None) -> None:
    """A success message offering to undo that write. It must be the last message."""
    messages.success(request, text, extra_tags=str(event_id or "toast"))


@require_POST
@busy_503
def job_add(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk, is_tool=True, tracked_individually=True)
    units = part.stock_items.select_related("location").filter(quantity__gt=0)
    if not units:
        raise Http404("There is no such tool in stock.")
    # Named among all rows, as the page that showed the picker does.
    rows = part.stock_items.select_related("location")
    labels = unit_names(rows, location_paths([item.location for item in rows]))
    form = JobForm(request.POST, units=units, labels=labels, prefix="job")
    formset = SupplyFormSet(request.POST, prefix="supply")
    if all([form.is_valid(), formset.is_valid()]):
        item = form.cleaned_data.get("item") or form.only
        try:
            with transaction.atomic(), audit_action("job.create") as a:
                job = tools.save_job(
                    item, **form.service_fields(), supplies=chosen_supplies(formset)
                )
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            _toast(request, f"Added {job.name}.", a.event_id)
            return redirect("inventory:part_detail", pk=part.pk)
    return _stock_response(request, part, 422, job_form=form, supply_formset=formset)


@busy_503
def job_edit(request: HttpRequest, pk: int) -> HttpResponse:
    job = _job(pk)
    supplies = list(job.supplies.select_related("part"))
    data = request.POST or None
    form = JobForm(data, job=job, prefix="job")
    formset = SupplyFormSet(data, initial=supply_initial(supplies), prefix="supply")
    if request.method == "POST" and all([form.is_valid(), formset.is_valid()]):
        try:
            with transaction.atomic(), audit_action("job.update") as a:
                tools.save_job(
                    None,
                    job=job,
                    **form.service_fields(),
                    supplies=chosen_supplies(formset),
                )
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            _toast(request, f"Saved {form.cleaned_data['name']}.", a.event_id)
            return redirect("inventory:part_detail", pk=job.stock_item.part_type_id)
    context = {
        "job": job,
        "part": job.stock_item.part_type,
        "form": form,
        "formset": formset,
        "section": "/tools/",
    }
    return render(request, "inventory/tools/job_form.html", context)


@require_POST
@busy_503
def job_delete(request: HttpRequest, pk: int) -> HttpResponse:
    job = _job(pk)
    with transaction.atomic(), audit_action("job.delete") as a:
        tools.delete_job(job)
    _toast(request, f"Deleted {job.name}.", a.event_id)
    return redirect("inventory:part_detail", pk=job.stock_item.part_type_id)


@require_POST
@busy_503
def job_done(request: HttpRequest, pk: int) -> HttpResponse:
    job = _job(pk)
    part = job.stock_item.part_type
    form = DoneForm(job, request.POST)
    if form.is_valid():
        try:
            with transaction.atomic(), audit_action("job.done") as a:
                _, short = tools.done(
                    job,
                    form.cleaned_data["done_on"],
                    note=form.cleaned_data["note"],
                    amounts=form.amounts(),
                    seen=form.cleaned_data["seen"],
                )
        except SERVICE_ERRORS as exc:
            # A fresh page: the job may be finished, with no form left to show it on.
            messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
            return redirect("inventory:part_detail", pk=part.pk)
        else:
            for text in short:
                messages.warning(request, text)
            _toast(request, f"Done: {job.name}.", a.event_id)
            return redirect("inventory:part_detail", pk=part.pk)
    return _stock_response(request, part, 422, done_form=form, done_job=job.pk)


# --- take-outs, condition and write-off ------------------------------------------


def _tool(pk: int) -> PartType:
    return get_object_or_404(PartType, pk=pk, is_tool=True)


def _row(part: PartType, pk: int) -> StockItem:
    return get_object_or_404(part.stock_items, pk=pk)


def _key(part: PartType, request: HttpRequest, field: str) -> int | None:
    """Which unit's form was posted, for an individual tool (see `ToolPage`)."""
    if not part.tracked_individually:
        return None
    posted = request.POST.get(field, "").removeprefix("item:")
    return int(posted) if posted.isdecimal() else 0


def _refused(
    request: HttpRequest, part: PartType, kind: str, key: int | None, form
) -> HttpResponse:
    return _stock_response(request, part, 422, tool_form=(kind, key, form))


def _write(
    request: HttpRequest,
    part: PartType,
    action: str,
    write: Callable[[], str],
    warning: str = "",
) -> HttpResponse:
    """Run one tool write and go back to a fresh tool page, where an undo is offered.
    `write` returns the success message."""
    try:
        with transaction.atomic(), audit_action(action) as a:
            text = write()
    except SERVICE_ERRORS as exc:
        messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
    else:
        if warning:
            messages.warning(request, warning)
        _toast(request, text, a.event_id)
    return redirect("inventory:part_detail", pk=part.pk)


@require_POST
@busy_503
def take_out(request: HttpRequest, pk: int) -> HttpResponse:
    part = _tool(pk)
    key = _key(part, request, "item")
    form = ToolPage(part).take_out_form(key, request.POST)
    if not form.is_valid():
        return _refused(request, part, "take_out", key, form)
    data = form.cleaned_data
    item = _row(part, data["item"])

    def write() -> str:
        tools.take_out(
            item,
            data.get("quantity", 1),
            project=data["project"],
            holder=data["holder"],
            seen=data["seen"],
        )
        return f"Took out {part.name}."

    broken = item.condition == StockItem.Condition.BROKEN
    warning = f"{part.name} is broken." if broken else ""
    return _write(request, part, "tool.take_out", write, warning)


@require_POST
@busy_503
def return_tool(request: HttpRequest, pk: int) -> HttpResponse:
    checkout = get_object_or_404(
        Checkout.objects.select_related("stock_item__part_type"), pk=pk
    )
    part = checkout.stock_item.part_type
    form = ToolPage(part).return_form(checkout, request.POST)
    if not form.is_valid():
        return _refused(request, part, "return", checkout.pk, form)
    data = form.cleaned_data

    def write() -> str:
        tools.return_tool(checkout, data.get("quantity"), seen=data["seen"])
        return f"Returned {part.name}."

    return _write(request, part, "tool.return", write)


@require_POST
@busy_503
def set_condition(request: HttpRequest, pk: int) -> HttpResponse:
    part = _tool(pk)
    key = _key(part, request, "item")
    form = ToolPage(part).condition_form(key, request.POST)
    if not form.is_valid():
        return _refused(request, part, "condition", key, form)
    data = form.cleaned_data
    item = _row(part, data["item"])

    def write() -> str:
        tools.set_condition(item, data["condition"])
        return f"Saved the condition of {part.name}."

    return _write(request, part, "tool.condition", write)


@require_POST
@busy_503
def set_kit(request: HttpRequest, pk: int) -> HttpResponse:
    part = _tool(pk)
    key = _key(part, request, "item")
    item = _row(part, key)
    form = ToolPage(part).kit_form(item.pk, request.POST)
    if form.is_valid():
        try:
            with transaction.atomic(), audit_action("tool.kit") as a:
                tools.set_kit(item, form.chosen(), seen=form.cleaned_data["seen"])
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            _toast(request, f"Saved the contents of {part.name}.", a.event_id)
            return redirect("inventory:part_detail", pk=part.pk)
    return _refused(request, part, "kit", item.pk, form)


@require_POST
@busy_503
def write_off(request: HttpRequest, pk: int) -> HttpResponse:
    part = _tool(pk)
    key = _key(part, request, "source")
    form = ToolPage(part).write_off_form(key, request.POST)
    if not form.is_valid():
        return _refused(request, part, "write_off", key, form)
    data = form.cleaned_data
    kind, source = data["source"]
    checkout = None
    if kind == "out":
        checkout = get_object_or_404(Checkout, pk=source, stock_item__part_type=part)
    item = checkout.stock_item if checkout else _row(part, source)

    def write() -> str:
        tools.write_off(
            item,
            data.get("quantity", 1),
            data["reason"],
            checkout=checkout,
            seen=data["seen"],
        )
        return f"Wrote off {part.name}."

    return _write(request, part, "tool.write_off", write)
