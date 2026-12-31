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
from django.db import OperationalError, transaction
from django.db.models import Count, Prefetch
from django.db.models.functions import Lower
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.vary import vary_on_headers
from django_htmx.http import HttpResponseClientRefresh

from audit.recorder import audit_action
from inventory.csvio import format_price
from inventory.filters import PartTypeFilter
from inventory.forms_catalog import (
    SERVICE_ERRORS,
    AdjustForm,
    AttributeForm,
    CategoryForm,
    PartTypeForm,
    QuickStockForm,
    ReceiveForm,
    SetQuantityForm,
    chosen_row,
    container_text,
    kept_unit,
    row_amount,
)
from inventory.jobs_page import maintenance
from inventory.labels import location_paths, unit_names
from inventory.models import (
    AttributeDefinition,
    Category,
    Location,
    PartType,
    StockItem,
    TaskSupply,
)
from inventory.services import catalog, stock
from inventory.tool_page import tool_context
from inventory.units import SCALE, UNIT_LABELS, UNITS, format_amount
from inventory.views_locations import breadcrumb
from projects.models import Consumption, ProjectLine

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


def _containers(part: PartType) -> str:
    """ "2 bottles": how many containers still hold something."""
    if part.container_size is None:
        return ""
    count = len(part.stocked)
    return f"{count} {part.container_word(count)}"


@vary_on_headers("HX-Request")
@busy_503
def part_list(request: HttpRequest) -> HttpResponse:
    stocked = StockItem.objects.filter(quantity__gt=0).select_related("location")
    parts = PartTypeFilter(
        request.GET,
        queryset=PartType.objects.filter(is_tool=False)
        .select_related("category")
        .prefetch_related(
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
        "rows": [
            part_row(p) | {"place": _place(p, paths), "containers": _containers(p)}
            for p in page.object_list
        ],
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
    values = {
        k.removeprefix(start): v for k, v in posted.items() if k.startswith(start)
    }
    # An AmountInput takes its unit as part of its value.
    for name in [n for n in values if f"{n}_unit" in values and prefix != "quick"]:
        values[name] = (values[name], values[f"{name}_unit"])
    return values


def _stock_context(
    part: PartType,
    *,
    posted: Any = None,
    scanned: str | None = None,
    chosen: str | None = None,
    before: dict | None = None,
    **forms: Any,
) -> dict[str, Any]:
    """Everything the stock section shows; forms not given are unbound, refilled from `posted`."""
    part = PartType.objects.select_related("category").get(pk=part.pk)
    rows = part.stock_items.select_related("location")
    paths = location_paths([item.location for item in rows])
    refused = (posted or {}).get("quick-item")  # sent by a quick form that failed
    chosen = chosen or refused
    container = part.container_size is not None
    # An emptied container is done with: the one-tap buttons move to the next.
    if (
        container
        and not refused
        and any(str(i.pk) == chosen and not i.quantity for i in rows)
    ):
        chosen = None
    # A refused row that is gone selects no other: the next tap would use that one.
    gone = bool(refused) and refused not in {str(i.pk) for i in rows}
    selected = None if gone else _selected_row(rows, chosen, scanned)
    moved = _moved(before, part) if before else {}
    items = [
        {
            "item": item,
            "where": paths[item.location_id],
            "quantity": row_amount(item, part),
            "moved": moved.get(item.pk, ""),
        }
        for item in rows
        if item.quantity or str(item.pk) == scanned
    ]
    # What projects hold cannot be taken, whichever row it is in.
    can_take = bool(selected) and (
        min(selected.quantity, part.on_hand - part.reserved) > 0
    )
    holders = [
        {"line": line, "reserved": _qty(line.reserved, part)}
        for line in ProjectLine.objects.filter(
            part_type=part,
            reserved__gt=0,
            project__status__in=stock.HOLDING_STATUSES,
        ).select_related("project")
    ]
    names = unit_names(rows, paths)
    texts = {
        item.pk: container_text(item, part, paths[item.location_id])
        if container
        else f"{names[item.pk]}: {_qty(item.quantity, part)}"
        for item in rows
    }
    # Emptied instances are history, not somewhere to take from.
    choices = [
        (item.pk, texts[item.pk])
        for item in rows
        if item.quantity or not item.is_instance or item == selected
    ]
    bound = {
        key: forms.get(key) or cls(part, prefix=kind, initial=_posted(kind, posted))
        for kind, (key, cls) in STOCK_FORMS.items()
    }
    if container:
        for key in ("adjust_form", "set_form"):
            field = bound[key].fields["item"]
            field.initial = selected.pk if selected else None
            # Display only: a row the form already holds stays listed even if emptied.
            held = str(bound[key]["item"].value())
            # Emptied ones too: a wrong count of 0 has to be correctable.
            listed = [(item.pk, texts[item.pk]) for item in rows]
            # Holding a row that is gone: blank, or the browser takes the first one.
            if held not in {str(pk) for pk, _ in listed}:
                listed.insert(0, ("", field.empty_label))
            field.widget.choices = listed
    holding = sum(1 for item in rows if item.quantity)
    return {
        "row": part_row(part),
        "part": part,
        "container": part.container_word(1) if container else "",
        "containers": part.container_word(2) if container else "",
        "container_count": holding,
        "container_full": _qty(part.container_size, part) if container else "",
        "attributes": [
            (defn.label, part.attributes[defn.key])
            for defn in part.category.attribute_definitions.all()
            if defn.key in part.attributes
        ],
        "items": items,
        "has_rows": bool(rows),  # emptied rows can still be adjusted or recounted
        "moved": moved,
        "step": UNITS[part.unit].step,
        "selected": selected,
        "gone": gone,
        "can_take": can_take,
        "crumbs": breadcrumb(selected.location) if selected else [],
        "where": paths[selected.location_id] if selected else "",
        "bins": _bins(part, selected) if selected else [],
        "choices": choices,
        "holders": holders,
        "maintenance": maintenance(part, forms),
        "tool": tool_context(part, forms.get("tool_form")),
        "section": "/tools/" if part.is_tool else None,
        **bound,
        "notice": forms.get("notice"),
        "event_id": forms.get("event_id"),
        "error": forms.get("error"),
        "oob": forms.get("oob", False),
    }


def _selected_row(
    rows: Any, chosen: str | None, scanned: str | None
) -> StockItem | None:
    """The row the one-tap buttons act on: the one picked, else scanned, else the
    smallest that still holds something."""
    by_pk = {str(item.pk): item for item in rows}
    if picked := by_pk.get(chosen or "") or by_pk.get(scanned or ""):
        return picked
    return min(
        rows, key=lambda item: (not item.quantity, item.quantity, item.pk), default=None
    )


def _bins(part: PartType, selected: StockItem) -> list[dict[str, Any]]:
    """The selected row's location and its siblings, as a cabinet; none at the top level."""
    parent = selected.location.parent_id
    if parent is None:
        return []
    held: dict[int, list[tuple[int, int, str]]] = {}
    for location, *row in (
        StockItem.objects.filter(location__parent_id=parent, quantity__gt=0)
        .order_by(Lower("part_type__category__name"), "pk")
        .values_list("location_id", "pk", "part_type_id", "part_type__category__name")
    ):
        held.setdefault(location, []).append(tuple(row))
    bins = []
    for location in Location.objects.filter(parent_id=parent).order_by(
        Lower("name"), "pk"
    ):
        stocked = held.get(location.pk, [])
        url = None
        if len({part_id for _, part_id, _ in stocked}) > 1:
            url = f"/locations/{location.pk}/"
        elif stocked:
            item_pk, part_id, _ = stocked[0]
            url = reverse("inventory:part_detail", args=[part_id]) + f"?stock={item_pk}"
        bins.append(
            {
                "name": location.name,
                "category": stocked[0][2] if stocked else "Empty",
                "url": url,
                "open": location.pk == selected.location_id,
            }
        )
    return bins


def _amounts(part: PartType) -> dict:
    """The numbers the stock section shows, to tell which ones a write changed."""
    on_hand, reserved = PartType.objects.values_list("on_hand", "reserved").get(
        pk=part.pk
    )
    return {
        "on_hand": on_hand,
        "reserved": reserved,
        "available": on_hand - reserved,
        **dict(part.stock_items.values_list("pk", "quantity")),
    }


def _moved(before: dict, part: PartType) -> dict:
    """The motion class for each number that changed; a new row counts as added."""
    return {
        key: "hw-up" if value > before.get(key, 0) else "hw-down"
        for key, value in _amounts(part).items()
        if value != before.get(key, 0)
    }


@busy_503
def part_detail(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk)
    # "quick-item" is the row select asking for its bins.
    chosen = request.GET.get("quick-item") or request.GET.get("stock")
    context = _stock_context(part, scanned=chosen)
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
    tool = "tool" in request.GET  # the Tools page's "New tool" button
    form = PartTypeForm(category, request.POST or None, initial={"is_tool": tool})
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
        {"form": form, "category": category, "part": None, "tool": tool},
    )


def _unit_change_rows(
    part: PartType, change: catalog.UnitChange, container: str
) -> list[tuple[str, str, str]]:
    """`(what, now, after)` for every figure a unit change rewrites."""

    def amount(base: int | None, unit: str) -> str:
        return "none" if base is None else format_amount(base, unit)

    def row(what: str, now: int | None, after: int | None) -> tuple[str, str, str]:
        return what, amount(now, change.old), amount(after, change.new)

    after = change.part
    items = [r for r, _ in change.rows if isinstance(r, StockItem)]
    paths = location_paths([item.location for item in items])
    names = unit_names(items, paths)
    rows = []
    if items:
        rows += [
            row("On hand", part.on_hand, after["on_hand"]),
            row("Reserved", part.reserved, after["reserved"]),
            row(
                "Available",
                part.on_hand - part.reserved,
                after["on_hand"] - after["reserved"],
            ),
        ]
    if part.min_stock is not None or after["min_stock"] is not None:
        rows.append(row("Minimum stock", part.min_stock, after["min_stock"]))
    if part.container_size is not None or after["container_size"] is not None:
        what = f"Full {PartType(container=container).container_word(1)}"
        rows.append(row(what, part.container_size, after["container_size"]))
    for old, new in change.rows:
        match old:
            case Consumption():  # shown as its project's "used"
                continue
            case StockItem():
                where = names.get(old.pk) or paths[old.location_id]
                if old.quantity:
                    rows.append(row(where, old.quantity, new["quantity"]))
                if old.initial_quantity is not None:
                    rows.append(
                        row(
                            f"{where}, full amount",
                            old.initial_quantity,
                            new["initial_quantity"],
                        )
                    )
            case ProjectLine():
                what = f"Project: {old.project.name}"
                rows.append(row(what, old.quantity, new["quantity"]))
                for name, label in (("reserved", "reserved"), ("consumed", "used")):
                    if held := getattr(old, name):
                        rows.append(row(f"{what}, {label}", held, new[name]))
            case TaskSupply():
                tool = old.task.stock_item.part_type.name
                what = f"Job: {old.task.name} ({tool}), per run"
                rows.append(row(what, old.quantity, new["quantity"]))
    if part.price_micros is not None or after["price_micros"] is not None:
        now, then = (
            "none" if p is None else f"{format_price(p)} per {UNIT_LABELS[u]}"
            for p, u in (
                (part.price_micros, change.old),
                (after["price_micros"], change.new),
            )
        )
        rows.append(("Price per unit", now, then))
    return rows


@busy_503
def part_edit(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType.objects.select_related("category"), pk=pk)
    confirmed = request.POST.get("confirm")
    seen = part.updated_at.isoformat()
    if confirmed and request.POST.get("seen") != seen:
        # Sent twice, or the part was saved since: the posted form would overwrite it.
        messages.info(
            request,
            f"{part.name} changed since that page was shown. This changed nothing.",
        )
        return redirect("inventory:part_detail", pk=part.pk)
    form = PartTypeForm(part.category, request.POST or None, part=part)
    if request.method == "POST" and form.is_valid():
        fields = form.service_fields()
        try:
            if form.converting():
                stated = ("min_stock", "container_size", "price_micros")
                given = {k: fields[k] for k in stated if k in fields}
                change = catalog.plan_unit_change(part, fields["unit"], **given)
                if confirmed != change.token:
                    context = {
                        "part": part,
                        "token": change.token,
                        "seen": seen,
                        "stale": bool(confirmed),
                        "old": UNIT_LABELS[change.old],
                        "new": UNIT_LABELS[change.new],
                        "decimals": len(str(SCALE[change.new])) - 1,
                        "rows": _unit_change_rows(part, change, fields["container"]),
                        "posted": [
                            (name, values)
                            for name, values in request.POST.lists()
                            if name not in ("csrfmiddlewaretoken", "confirm", "seen")
                        ],
                    }
                    return render(request, T + "part_unit_change.html", context)
            catalog.update_part_type(part, **fields)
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
    "quick": ("quick_form", QuickStockForm),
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
            before = _amounts(part) if request.htmx else None
            data = form.cleaned_data
            receiving = kind == "receive" or data.get("do", "").startswith("add")
            action = "stock.receive" if receiving else "stock.adjust"
            try:
                # The services join this action, so its event is the write to undo.
                with transaction.atomic(), audit_action(action) as a:
                    notice = write(part, data)
            except SERVICE_ERRORS as exc:
                form.add_service_error(exc)
            else:
                if request.htmx and not part.is_tool:
                    return _stock_response(
                        request,
                        part,
                        notice=notice,
                        event_id=a.event_id,
                        before=before,
                        chosen=request.POST.get("quick-item"),
                        # The amount is cleared; the unit it was typed in stays.
                        posted={
                            k: v
                            for k, v in request.POST.items()
                            if k == "quick-amount_unit"
                        },
                    )
                messages.success(request, notice, extra_tags=str(a.event_id or "toast"))
                if request.htmx:  # a tool's Maintenance section changes with its stock
                    return HttpResponseClientRefresh()
                return redirect("inventory:part_detail", pk=part.pk)
    except OperationalError:
        error = "The database is busy. Try again in a moment."
        return _stock_response(request, part, 503, error=error, posted=request.POST)
    except PermissionDenied as exc:
        return _stock_response(request, part, 403, error=str(exc), posted=request.POST)
    return _stock_response(request, part, 422, posted=request.POST, **{key: form})


def _receive(part: PartType, data: dict) -> str:
    if "count" in data:
        count, size = data["count"], data["size"]
        stock.receive_containers(
            part, data["location"], count, size=size, label=data["label"]
        )
        return (
            f"Received {count} {part.container_word(count)} of {_qty(size, part)} "
            f"of {part.name} at {data['location'].name}."
        )
    item = stock.receive(
        part,
        data["location"],
        data["quantity"],
        label=data["label"],
        initial_quantity=data.get("initial_quantity"),
    )
    return f"Received {_qty(data['quantity'], part)} of {part.name} at {item.location.name}."


def _adjust(part: PartType, data: dict) -> str:
    stock.adjust(data["item"], data["delta"], reason=data["reason"])
    verb = "Received" if data["delta"] > 0 else "Used"
    return f"{verb} {_qty(abs(data['delta']), part)} of {part.name}."


def _quick(part: PartType, data: dict) -> str:
    item, quantity = data["item"], data["quantity"]
    where = location_paths([item.location])[item.location_id]
    if data["do"].startswith("add"):
        stock.receive(part, item.location, quantity)
        return f"Received {_qty(quantity, part)} of {part.name} at {where}."
    stock.adjust(item, -quantity)
    return f"Used {_qty(quantity, part)} of {part.name} from {where}."


def _set(part: PartType, data: dict) -> str:
    stock.set_quantity(data["item"], data["quantity"], reason=data["reason"])
    return f"Counted {_qty(data['quantity'], part)} of {part.name}."


@require_POST
def part_stock_receive(request: HttpRequest, pk: int) -> HttpResponse:
    return _stock_write(request, pk, "receive", _receive)


@require_POST
def part_stock_adjust(request: HttpRequest, pk: int) -> HttpResponse:
    return _stock_write(request, pk, "adjust", _adjust)


@require_POST
def part_stock_quick(request: HttpRequest, pk: int) -> HttpResponse:
    return _stock_write(request, pk, "quick", _quick)


@require_POST
def part_stock_set(request: HttpRequest, pk: int) -> HttpResponse:
    return _stock_write(request, pk, "set", _set)


@require_GET
def unit_select(request: HttpRequest) -> HttpResponse:
    """The unit dropdown for an amount field whose part, stock row or unit was just chosen
    in the same form (htmx). The choice arrives under its field's name, maybe prefixed."""
    chosen = {key.rsplit("-", 1)[-1]: value for key, value in request.GET.items()}
    unit = chosen.get("unit")
    if part := chosen_row(PartType.objects, chosen.get("part")):
        unit = part.unit
    elif item := chosen_row(StockItem.objects, chosen.get("item")):
        unit = item.part_type.unit
    name = chosen.get("name", "")
    context = {
        "unit": unit,
        "name": name,
        "id": f"id_{name}",
        "selected": kept_unit(request.GET, name, unit),
    }
    return render(request, "inventory/_unit_select.html", context)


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
