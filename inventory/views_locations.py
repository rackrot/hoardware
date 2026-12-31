"""Locations UI (PLAN S9): tree, detail, and forms over the location and stock services.

Views never write models. Service refusals (`InUse`, `InvalidMove`, `StockError`,
`ValidationError`) come back as inline errors with nothing changed: a 400 page, or for
htmx a 422 fragment (the global htmx config swaps 422).

Deviation from PLAN S9: the tree shows part-type and stock-row counts per subtree, not a
summed on-hand, because quantities in different units cannot be added.
"""

from collections import defaultdict
from collections.abc import Callable

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from audit.recorder import audit_action
from inventory.models import Location, StockItem
from inventory.services import locations as location_service
from inventory.services import stock
from inventory.services.catalog import InUse, InvalidMove
from inventory.units import format_quantity, parse_quantity

MOVE_CANDIDATE_LIMIT = 200
SEPARATOR = " > "


class NameForm(forms.Form):
    name = forms.CharField(max_length=100)


class CreateForm(NameForm):
    parent = forms.ModelChoiceField(Location.objects.all(), required=False)


class MoveForm(forms.Form):
    parent = forms.ModelChoiceField(Location.objects.all(), required=False)


class MoveStockForm(forms.Form):
    item = forms.ModelChoiceField(StockItem.objects.all())
    quantity = forms.CharField(required=False)
    quantity_unit = forms.CharField(required=False)
    q = forms.CharField(required=False)


def _run(form: forms.Form, call: Callable[[], object]) -> bool:
    """Run a service call; copy a refusal onto the form. True when it succeeded."""
    try:
        call()
    except (InUse, InvalidMove, stock.StockError) as exc:
        form.add_error(None, str(exc))
    except ValidationError as exc:
        form.add_error(None, exc.messages)
    else:
        return True
    return False


def _labels() -> dict[int, str]:
    """Full path of names ("Shop > Shelf 2 > Bin A3") for every location id."""
    names = {loc.pk: loc for loc in Location.objects.all()}
    labels = {}
    for loc in names.values():
        ids = [int(i) for i in loc.path.strip("/").split("/")]
        labels[loc.pk] = SEPARATOR.join(names[i].name for i in ids if i in names)
    return labels


def breadcrumb(loc: Location) -> list[Location]:
    ids = [int(i) for i in loc.path.strip("/").split("/")]
    by_id = Location.objects.in_bulk(ids)
    return [by_id[i] for i in ids if i in by_id]


def _by_name(node: dict) -> str:
    return node["loc"].name.casefold()


def _tree_nodes() -> list[dict]:
    """Nested nodes with the stock rows and part types held in each subtree."""
    locs = list(Location.objects.all())
    parts: dict[int, set[int]] = defaultdict(set)
    rows: dict[int, int] = defaultdict(int)
    held = StockItem.objects.filter(quantity__gt=0).values_list(
        "location__path", "part_type_id"
    )
    for path, part_id in held:
        for loc_id in (int(i) for i in path.strip("/").split("/")):
            parts[loc_id].add(part_id)
            rows[loc_id] += 1
    nodes = {
        loc.pk: {
            "loc": loc,
            "children": [],
            "part_count": len(parts[loc.pk]),
            "row_count": rows[loc.pk],
        }
        for loc in locs
    }
    roots: list[dict] = []
    for loc in locs:
        siblings = nodes[loc.parent_id]["children"] if loc.parent_id else roots
        siblings.append(nodes[loc.pk])
    for node in [*nodes.values()]:
        node["children"].sort(key=_by_name)
    return sorted(roots, key=_by_name)


def _tree_page(request: HttpRequest, create=None, status=200) -> HttpResponse:
    context = {"roots": _tree_nodes(), "create_form": create}
    return render(request, "inventory/locations/tree.html", context, status=status)


def _detail_page(
    request: HttpRequest,
    loc: Location,
    bound: dict | None = None,
    status: int = 200,
    notice: str = "",
    q: str | None = None,
    event_id: int | None = None,
) -> HttpResponse:
    bound = bound or {}
    q = (
        (request.GET.get("q") or request.POST.get("q") or "").strip()
        if q is None
        else q
    )
    labels = _labels()
    below = Location.objects.filter(path__startswith=loc.path).values("pk")
    candidates = (
        StockItem.objects.exclude(location=loc)
        # An empty tracked item (a spool) can still be moved; an empty lot cannot.
        .exclude(quantity=0, is_instance=False)
        .select_related("part_type")
    )
    if q:
        candidates = candidates.filter(part_type__name__icontains=q)
    found = list(
        candidates.order_by("part_type__name", "location__path", "id")[
            : MOVE_CANDIDATE_LIMIT + 1
        ]
    )
    # The row the move form shows as chosen, for its unit dropdown.
    move_form = bound.get("move_stock")
    item_id = move_form["item"].value() if move_form else None
    chosen = next(
        (c for c in found if str(c.pk) == item_id), found[0] if found else None
    )
    context = {
        "move_unit": chosen.part_type.unit if chosen else None,
        "unit_swap_url": f"{reverse('inventory:unit_select')}?name=quantity_unit",
        "loc": loc,
        "breadcrumb": breadcrumb(loc),
        "breadcrumb_path": labels[loc.pk],
        "children": sorted(loc.children.all(), key=lambda c: c.name.casefold()),
        "lots": [
            {"item": i, "quantity": format_quantity(i.quantity, i.part_type.unit)}
            for i in loc.stock_items.filter(quantity__gt=0)
            .select_related("part_type")
            .order_by("part_type__name", "id")
        ],
        "move_targets": sorted(
            (
                {"pk": t.pk, "label": labels[t.pk]}
                for t in Location.objects.exclude(pk__in=below)
            ),
            key=lambda t: t["label"].casefold(),
        ),
        "candidates": [
            {
                "item": c,
                "quantity": format_quantity(c.quantity, c.part_type.unit),
                "where": labels[c.location_id],
            }
            for c in found[:MOVE_CANDIDATE_LIMIT]
        ],
        "truncated": len(found) > MOVE_CANDIDATE_LIMIT,
        "limit": MOVE_CANDIDATE_LIMIT,
        "q": q,
        "forms": bound,
        "notice": notice,
        "event_id": event_id,
    }
    if request.htmx and ("move_stock" in bound or "q" in request.GET):
        return render(
            request,
            "inventory/locations/_stock_fragment.html",
            context,
            status=422 if status == 400 else status,
        )
    return render(request, "inventory/locations/detail.html", context, status=status)


def location_tree(request: HttpRequest) -> HttpResponse:
    return _tree_page(request)


@require_POST
def location_create(request: HttpRequest) -> HttpResponse:
    form = CreateForm(request.POST)
    parent = form.cleaned_data["parent"] if form.is_valid() else None
    if form.is_valid() and _run(
        form,
        lambda: location_service.create_location(form.cleaned_data["name"], parent),
    ):
        messages.success(request, f"Created {form.cleaned_data['name']}.")
        if parent:
            return redirect("inventory:location_detail", parent.pk)
        return redirect("inventory:location_tree")
    parent_id = request.POST.get("parent", "")
    if parent_id.isdecimal() and (loc := Location.objects.filter(pk=parent_id).first()):
        return _detail_page(request, loc, {"create": form}, status=400)
    return _tree_page(request, form, status=400)


def location_detail(request: HttpRequest, pk: int) -> HttpResponse:
    return _detail_page(request, get_object_or_404(Location, pk=pk))


def _summary_of(action: str, write: Callable[[], object]) -> str:
    """Run one service write and return the activity sentence it recorded."""
    with transaction.atomic(), audit_action(action) as a:
        write()
    return a.summary


@require_POST
def location_rename(request: HttpRequest, pk: int) -> HttpResponse:
    loc = get_object_or_404(Location, pk=pk)
    form = NameForm(request.POST)
    done: list[str] = []
    if form.is_valid() and _run(
        form,
        lambda: done.append(
            _summary_of(
                "location.rename",
                lambda: location_service.rename_location(
                    loc, form.cleaned_data["name"]
                ),
            )
        ),
    ):
        messages.success(request, f"{done[0]}.")
        return redirect("inventory:location_detail", pk)
    return _detail_page(request, loc, {"rename": form}, status=400)


@require_POST
def location_move(request: HttpRequest, pk: int) -> HttpResponse:
    loc = get_object_or_404(Location, pk=pk)
    form = MoveForm(request.POST)
    done: list[str] = []
    if form.is_valid() and _run(
        form,
        lambda: done.append(
            _summary_of(
                "location.move",
                lambda: location_service.move_location(
                    loc, form.cleaned_data["parent"]
                ),
            )
        ),
    ):
        messages.success(request, f"{done[0]}.")
        return redirect("inventory:location_detail", pk)
    return _detail_page(request, loc, {"move": form}, status=400)


@require_POST
def location_delete(request: HttpRequest, pk: int) -> HttpResponse:
    loc = get_object_or_404(Location, pk=pk)
    parent_id = loc.parent_id
    form = forms.Form(request.POST)
    if _run(form, lambda: location_service.delete_location(loc)):
        messages.success(request, f"Deleted {loc.name}.")
        if parent_id:
            return redirect("inventory:location_detail", parent_id)
        return redirect("inventory:location_tree")
    return _detail_page(request, loc, {"delete": form}, status=400)


@require_POST
def location_move_stock(request: HttpRequest, pk: int) -> HttpResponse:
    """Move a stock row (or part of a lot) from elsewhere into this location."""
    loc = get_object_or_404(Location, pk=pk)
    form = MoveStockForm(request.POST)
    moved = []

    def move() -> None:
        item = form.cleaned_data["item"]
        if item.location_id == loc.pk:
            return
        text = form.cleaned_data["quantity"].strip()
        try:
            quantity = None
            if text:
                quantity = parse_quantity(
                    text,
                    item.part_type.unit,
                    typed_unit=form.cleaned_data["quantity_unit"],
                    current=item.quantity,
                )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        with transaction.atomic(), audit_action("stock.move") as a:
            stock.move(item, loc, quantity)
        moved.append((a.event_id, a.summary))

    if form.is_valid() and _run(form, move):
        event_id, summary = moved[0] if moved else (None, "")
        notice = f"{summary}." if moved else "That stock is already stored here."
        if request.htmx:
            return _detail_page(
                request, loc, {"move_stock": None}, notice=notice, event_id=event_id
            )
        (messages.success if moved else messages.info)(
            request, notice, extra_tags=str(event_id or "toast")
        )
        return redirect("inventory:location_detail", pk)
    return _detail_page(request, loc, {"move_stock": form}, status=400)
