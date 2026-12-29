"""Catalog UI: parts list and detail, part forms, categories and stock forms (PLAN S8).

Views read models and call `inventory.services.*` for every write. Refused writes
(`CatalogError`, `StockError`, `ValidationError`) come back as form errors, a busy
database as a 503; neither is a 500.
"""

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.contrib import messages
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.paginator import Paginator
from django.db import OperationalError
from django.db.models import Count, Prefetch
from django.db.models.functions import Lower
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
from inventory.labels import location_paths
from inventory.models import AttributeDefinition, Category, PartType, StockItem
from inventory.services import catalog, stock
from inventory.units import format_amount
from projects.models import ProjectLine

PAGE_SIZE = 50
T = "inventory/catalog/"


def busy_503[**P](view: Callable[P, HttpResponse]) -> Callable[P, HttpResponse]:
    """A locked database is a retryable 503, not a crash."""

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
    return format_amount(base, part.unit)


def part_row(part: PartType) -> dict[str, Any]:
    """A part with its quantities formatted for display."""
    low = part.min_stock is not None and part.on_hand - part.reserved < part.min_stock
    return {
        "part": part,
        "on_hand": _qty(part.on_hand, part),
        "reserved": _qty(part.reserved, part),
        "available": _qty(part.on_hand - part.reserved, part),
        "min_stock": None if part.min_stock is None else _qty(part.min_stock, part),
        "low": low,
    }


# --- parts -----------------------------------------------------------------


def _place(part: PartType, paths: dict[int, str]) -> str:
    """Where the largest stock row is, plus how many other locations hold the part."""
    if not part.stocked:
        return ""
    others = len({item.location_id for item in part.stocked}) - 1
    place = paths[part.stocked[0].location_id]
    return f"{place} +{others}" if others else place


@vary_on_headers("HX-Request")
@busy_503
def part_list(request: HttpRequest) -> HttpResponse:
    stocked = StockItem.objects.filter(quantity__gt=0).select_related("location")
    parts = PartTypeFilter(
        request.GET,
        queryset=PartType.objects.select_related("category").prefetch_related(
            "photos",
            Prefetch("stock_items", stocked.order_by("-quantity", "id"), "stocked"),
        ),
    )
    page = Paginator(parts.qs, PAGE_SIZE).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    paths = location_paths(
        [item.location for p in page.object_list for item in p.stocked]
    )
    context = {
        "filter": parts,
        "filtered": any(request.GET.get(name) for name in parts.filters),
        "page": page,
        "rows": [part_row(p) | {"place": _place(p, paths)} for p in page.object_list],
        "query": query.urlencode(),
    }
    fragment = bool(request.htmx) and not request.htmx.history_restore_request
    context["oob"] = fragment
    template = "_part_results.html" if fragment else "part_list.html"
    return render(request, T + template, context)


def _posted(prefix: str, posted: Any) -> dict[str, str]:
    """Values typed into a form that was not submitted, kept across an error re-render."""
    if posted is None:
        return {}
    start = prefix + "-"
    return {k.removeprefix(start): v for k, v in posted.items() if k.startswith(start)}


def _stock_context(
    part: PartType, *, posted: Any = None, scanned: str | None = None, **forms: Any
) -> dict[str, Any]:
    """Everything the stock section shows; forms not given are unbound, refilled from `posted`."""
    part = PartType.objects.select_related("category").get(pk=part.pk)
    rows = part.stock_items.select_related("location")
    paths = location_paths([item.location for item in rows])
    items = [
        {
            "item": item,
            "where": paths[item.location_id],
            "quantity": _qty(item.quantity, part),
            "initial": (
                None
                if item.initial_quantity is None
                else _qty(item.initial_quantity, part)
            ),
        }
        for item in rows
        if item.quantity or str(item.pk) == scanned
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
        "has_rows": bool(rows),  # emptied rows can still be adjusted or recounted
        "holders": holders,
        **{
            key: forms.get(key) or cls(part, prefix=kind, initial=_posted(kind, posted))
            for kind, (key, cls) in STOCK_FORMS.items()
        },
        "notice": forms.get("notice"),
        "error": forms.get("error"),
        "oob": forms.get("oob", False),
    }


@busy_503
def part_detail(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk)
    context = _stock_context(part, scanned=request.GET.get("stock"))
    return render(request, T + "part_detail.html", context)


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

STOCK_FORMS = {
    "receive": ("receive_form", ReceiveForm),
    "adjust": ("adjust_form", AdjustForm),
    "set": ("set_form", SetQuantityForm),
}


def _stock_response(
    request: HttpRequest,
    part: PartType,
    status: int = 200,
    *,
    posted: Any = None,
    **extra: Any,
) -> HttpResponse:
    """Render the stock section (htmx) or the whole part page, with `status`."""
    context = _stock_context(part, posted=posted, oob=bool(request.htmx), **extra)
    template = "_stock_fragment.html" if request.htmx else "part_detail.html"
    return render(request, T + template, context, status=status)


def _stock_write(
    request: HttpRequest,
    pk: int,
    kind: str,
    write: Callable[[PartType, dict], str],
) -> HttpResponse:
    """Run one stock form: success refreshes, a refusal is a 422 with the inline error.

    A busy database (503) or read-only session (403) also returns the section with that
    status and a message, so htmx swaps something useful instead of a bare error page.
    """
    part = get_object_or_404(PartType, pk=pk)
    key, form_class = STOCK_FORMS[kind]
    form = form_class(part, request.POST, prefix=kind)
    try:
        if form.is_valid():
            try:
                notice = write(part, form.cleaned_data)
            except SERVICE_ERRORS as exc:
                form.add_service_error(exc)
            else:
                if request.htmx:
                    return _stock_response(request, part, notice=notice)
                messages.success(request, notice)
                return redirect("inventory:part_detail", pk=part.pk)
    except OperationalError:
        error = "The database is busy. Try again in a moment."
        return _stock_response(request, part, 503, error=error, posted=request.POST)
    except PermissionDenied as exc:
        return _stock_response(request, part, 403, error=str(exc), posted=request.POST)
    return _stock_response(request, part, 422, posted=request.POST, **{key: form})


def _receive(part: PartType, data: dict) -> str:
    item = stock.receive(
        part,
        data["location"],
        data["quantity"],
        label=data["label"],
        initial_quantity=data.get("initial_quantity"),
    )
    return f"Received {_qty(data['quantity'], part)} at {item.location.name}."


def _adjust(part: PartType, data: dict) -> str:
    stock.adjust(data["item"], data["delta"], reason=data["reason"])
    return f"Adjusted {part.name} by {_qty(data['delta'], part)}."


def _set(part: PartType, data: dict) -> str:
    stock.set_quantity(data["item"], data["quantity"], reason=data["reason"])
    return f"Set {part.name} to {_qty(data['quantity'], part)}."


@require_POST
def part_stock_receive(request: HttpRequest, pk: int) -> HttpResponse:
    return _stock_write(request, pk, "receive", _receive)


@require_POST
def part_stock_adjust(request: HttpRequest, pk: int) -> HttpResponse:
    return _stock_write(request, pk, "adjust", _adjust)


@require_POST
def part_stock_set(request: HttpRequest, pk: int) -> HttpResponse:
    return _stock_write(request, pk, "set", _set)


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
    categories = Category.objects.annotate(part_count=Count("part_types")).order_by(
        Lower("name")
    )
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
    except ObjectDoesNotExist:
        messages.error(request, "That category no longer exists.")
        return redirect("inventory:category_list")
    except SERVICE_ERRORS as exc:
        messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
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
    try:
        catalog.delete_attribute(defn)
    except ObjectDoesNotExist:
        messages.error(request, "That attribute no longer exists.")
        return redirect("inventory:category_detail", pk=defn.category_id)
    except SERVICE_ERRORS as exc:
        messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
        return redirect("inventory:category_detail", pk=defn.category_id)
    messages.success(request, f"Deleted attribute {defn.label}.")
    return redirect("inventory:category_detail", pk=defn.category_id)
