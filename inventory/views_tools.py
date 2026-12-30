"""The Tools page and maintenance jobs. A tool's own page is the part page
(`views_catalog.part_detail`)."""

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
from inventory.labels import location_paths
from inventory.models import MaintenanceTask, PartType, StockItem
from inventory.services import tools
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
    due = due_jobs(list(page.object_list))
    rows = [
        part_row(p) | {"place": _place(p, paths), "due": due.get(p.pk, [])}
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
    paths = location_paths([item.location for item in units])
    labels = {
        item.pk: paths[item.location_id] + (f" ({item.label})" if item.label else "")
        for item in units
    }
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
