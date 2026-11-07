"""Catalog UI: parts list and detail, part forms, categories and stock forms (PLAN S8).

Views read models and call `inventory.services.*` for every write. Refused writes
(`CatalogError`, `StockError`, `ValidationError`) come back as form errors, a busy
database as a 503; neither is a 500.
"""

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import OperationalError
from django.db.models import Count
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.decorators.vary import vary_on_headers

from inventory.filters import PartTypeFilter
from inventory.forms_catalog import (
    SERVICE_ERRORS,
    AdjustForm,
    AttributeForm,
    CategoryForm,
    PartTypeForm,
    ReceiveForm,
    SetQuantityForm,
)
from inventory.models import AttributeDefinition, Category, PartType
from inventory.services import catalog, stock
from inventory.units import format_quantity
from projects.models import ProjectLine

PAGE_SIZE = 50
T = "inventory/catalog/"
UNIT_LABELS = {"count": "pcs", "g": "g", "m": "m"}


def busy_503[**P](view: Callable[P, HttpResponse]) -> Callable[P, HttpResponse]:
    """A locked SQLite database is a retryable 503, not a crash."""

    @wraps(view)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> HttpResponse:
        try:
            return view(*args, **kwargs)
        except OperationalError:
            return HttpResponse(
                "The database is busy. Try again in a moment.",
                status=503,
                content_type="text/plain",
            )

    return wrapper


def _qty(base: int, part: PartType) -> str:
    return f"{format_quantity(base, part.unit)} {UNIT_LABELS[part.unit]}"


def part_row(part: PartType) -> dict[str, Any]:
    """A part with its quantities formatted for display."""
    low = part.min_stock is not None and part.on_hand < part.min_stock
    return {
        "part": part,
        "on_hand": _qty(part.on_hand, part),
        "reserved": _qty(part.reserved, part),
        "available": _qty(part.on_hand - part.reserved, part),
        "min_stock": None if part.min_stock is None else _qty(part.min_stock, part),
        "low": low,
    }


# --- parts -----------------------------------------------------------------


@vary_on_headers("HX-Request")
def part_list(request: HttpRequest) -> HttpResponse:
    parts = PartTypeFilter(
        request.GET, queryset=PartType.objects.select_related("category")
    )
    page = Paginator(parts.qs, PAGE_SIZE).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    context = {
        "filter": parts,
        "page": page,
        "rows": [part_row(p) for p in page.object_list],
        "query": query.urlencode(),
    }
    template = "_part_results.html" if request.htmx else "part_list.html"
    return render(request, T + template, context)


def _stock_context(part: PartType, **forms: Any) -> dict[str, Any]:
    """Everything the stock section shows; unbound forms fill in whatever is not given."""
    part = PartType.objects.select_related("category").get(pk=part.pk)
    items = [
        {
            "item": item,
            "quantity": _qty(item.quantity, part),
            "initial": (
                None
                if item.initial_quantity is None
                else _qty(item.initial_quantity, part)
            ),
        }
        for item in part.stock_items.select_related("location")
    ]
    holders = [
        {"line": line, "reserved": _qty(line.reserved, part)}
        for line in ProjectLine.objects.filter(
            part_type=part,
            reserved__gt=0,
            project__status__in=stock.HOLDING_STATUSES,
        ).select_related("project")
    ]
    return {
        "row": part_row(part),
        "part": part,
        "attributes": [
            (defn.label, part.attributes[defn.key])
            for defn in part.category.attribute_definitions.all()
            if defn.key in part.attributes
        ],
        "items": items,
        "holders": holders,
        "receive_form": forms.get("receive_form")
        or ReceiveForm(part, prefix="receive"),
        "adjust_form": forms.get("adjust_form") or AdjustForm(part, prefix="adjust"),
        "set_form": forms.get("set_form") or SetQuantityForm(part, prefix="set"),
        "notice": forms.get("notice"),
    }


def part_detail(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk)
    return render(request, T + "part_detail.html", _stock_context(part))


def _category_for_new_part(request: HttpRequest) -> Category | None:
    raw = request.GET.get("category", "")
    return Category.objects.filter(pk=raw).first() if raw.isdecimal() else None


@busy_503
def part_create(request: HttpRequest) -> HttpResponse:
    category = _category_for_new_part(request)
    if category is None:
        context = {"categories": Category.objects.all()}
        return render(request, T + "part_category_pick.html", context)
    form = PartTypeForm(category, request.POST or None)
    if request.method == "POST" and form.is_valid():
        fields = form.service_fields()
        try:
            part = catalog.create_part_type(
                category,
                fields.pop("name"),
                fields.pop("unit"),
                fields.pop("attributes"),
                **fields,
            )
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            messages.success(request, f"Added {part.name}.")
            return redirect("inventory:part_detail", pk=part.pk)
    return render(
        request,
        T + "part_form.html",
        {"form": form, "category": category, "part": None},
    )


@busy_503
def part_edit(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType.objects.select_related("category"), pk=pk)
    has_stock = part.stock_items.exists()
    form = PartTypeForm(
        part.category, request.POST or None, part=part, lock_unit=has_stock
    )
    if request.method == "POST" and form.is_valid():
        try:
            catalog.update_part_type(part, **form.service_fields())
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            messages.success(request, f"Saved {form.cleaned_data['name']}.")
            return redirect("inventory:part_detail", pk=part.pk)
    context = {"form": form, "category": part.category, "part": part}
    return render(request, T + "part_form.html", context)


# --- stock (htmx forms returning the refreshed stock section) --------------------


def _stock_write(
    request: HttpRequest,
    pk: int,
    key: str,
    form_class: type,
    prefix: str,
    write: Callable[[Any], str],
) -> HttpResponse:
    """Run one stock form: on success refresh, on refusal show the error inline."""
    part = get_object_or_404(PartType, pk=pk)
    form = form_class(part, request.POST, prefix=prefix)
    notice = None
    if form.is_valid():
        try:
            notice = write(form.cleaned_data)
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            form = None
    context = _stock_context(part, notice=notice, **({key: form} if form else {}))
    if request.htmx:
        return render(request, T + "_stock_section.html", context)
    if form is None:
        messages.success(request, notice)
        return redirect("inventory:part_detail", pk=part.pk)
    return render(request, T + "part_detail.html", context)


@require_POST
@busy_503
def part_stock_receive(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk)

    def write(data: dict) -> str:
        item = stock.receive(
            part,
            data["location"],
            data["quantity"],
            label=data["label"],
            initial_quantity=data.get("initial_quantity"),
        )
        return f"Received {_qty(data['quantity'], part)} at {item.location.name}."

    return _stock_write(request, pk, "receive_form", ReceiveForm, "receive", write)


@require_POST
@busy_503
def part_stock_adjust(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk)

    def write(data: dict) -> str:
        stock.adjust(data["item"], data["delta"], reason=data["reason"])
        return f"Adjusted {part.name} by {_qty(data['delta'], part)}."

    return _stock_write(request, pk, "adjust_form", AdjustForm, "adjust", write)


@require_POST
@busy_503
def part_stock_set(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk)

    def write(data: dict) -> str:
        stock.set_quantity(data["item"], data["quantity"], reason=data["reason"])
        return f"Set {part.name} to {_qty(data['quantity'], part)}."

    return _stock_write(request, pk, "set_form", SetQuantityForm, "set", write)


# --- categories and attribute definitions -------------------------------------------


@busy_503
def category_list(request: HttpRequest) -> HttpResponse:
    form = CategoryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            cat = catalog.create_category(**form.cleaned_data)
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            messages.success(request, f"Added category {cat.name}.")
            return redirect("inventory:category_detail", pk=cat.pk)
    categories = Category.objects.annotate(part_count=Count("part_types"))
    context = {"categories": categories, "form": form}
    return render(request, T + "category_list.html", context)


def _category_page(
    request: HttpRequest,
    cat: Category,
    category_form: CategoryForm | None = None,
    attribute_form: AttributeForm | None = None,
) -> HttpResponse:
    context = {
        "category": cat,
        "definitions": cat.attribute_definitions.all(),
        "category_form": category_form
        or CategoryForm(initial={"name": cat.name, "description": cat.description}),
        "attribute_form": attribute_form or AttributeForm(),
    }
    return render(request, T + "category_detail.html", context)


@busy_503
def category_detail(request: HttpRequest, pk: int) -> HttpResponse:
    cat = get_object_or_404(Category, pk=pk)
    if request.method != "POST":
        return _category_page(request, cat)
    form = CategoryForm(request.POST)
    if form.is_valid():
        try:
            catalog.update_category(cat, **form.cleaned_data)
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            messages.success(request, "Category saved.")
            return redirect("inventory:category_detail", pk=cat.pk)
    return _category_page(request, cat, category_form=form)


@require_POST
@busy_503
def category_delete(request: HttpRequest, pk: int) -> HttpResponse:
    cat = get_object_or_404(Category, pk=pk)
    try:
        catalog.delete_category(cat)
    except catalog.CatalogError as exc:
        messages.error(request, str(exc))
        return redirect("inventory:category_detail", pk=cat.pk)
    messages.success(request, f"Deleted category {cat.name}.")
    return redirect("inventory:category_list")


@require_POST
@busy_503
def attribute_add(request: HttpRequest, pk: int) -> HttpResponse:
    cat = get_object_or_404(Category, pk=pk)
    form = AttributeForm(request.POST)
    if form.is_valid():
        try:
            catalog.add_attribute(cat, **form.cleaned_data)
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            messages.success(request, "Attribute added.")
            return redirect("inventory:category_detail", pk=cat.pk)
    return _category_page(request, cat, attribute_form=form)


@busy_503
def attribute_edit(request: HttpRequest, pk: int) -> HttpResponse:
    defn = get_object_or_404(
        AttributeDefinition.objects.select_related("category"), pk=pk
    )
    form = AttributeForm(request.POST or None, editing=defn)
    if request.method == "POST" and form.is_valid():
        try:
            catalog.update_attribute(defn, **form.cleaned_data)
        except SERVICE_ERRORS as exc:
            form.add_service_error(exc)
        else:
            messages.success(request, "Attribute saved.")
            return redirect("inventory:category_detail", pk=defn.category_id)
    return render(request, T + "attribute_form.html", {"form": form, "defn": defn})


@require_POST
@busy_503
def attribute_delete(request: HttpRequest, pk: int) -> HttpResponse:
    defn = get_object_or_404(
        AttributeDefinition.objects.select_related("category"), pk=pk
    )
    catalog.delete_attribute(defn)
    messages.success(request, f"Deleted attribute {defn.label}.")
    return redirect("inventory:category_detail", pk=defn.category_id)
