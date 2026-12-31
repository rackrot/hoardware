"""QR labels and scan (PLAN S13). Read-only: nothing here changes state."""

from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from inventory.labels import (
    SEPARATOR,
    is_valid_code,
    location_paths,
    qr_svg,
    scan_url,
)
from inventory.models import Location, PartType, StockItem

MAX_LABELS = 200
KINDS = {"location": Location, "part": PartType, "item": StockItem}


def _scan_page(
    request: HttpRequest, error: str = "", entered: str = "", status: int = 200
) -> HttpResponse:
    context = {"error": error, "entered": entered}
    return render(request, "inventory/labels/scan.html", context, status=status)


@require_GET
def resolve(request: HttpRequest, code: str) -> HttpResponse:
    """Redirect a label code to its page. Targets come from reverse(), never from input."""
    if code[0] == "P":
        part = PartType.objects.filter(code=code).first()
        if part:
            return HttpResponseRedirect(
                reverse("inventory:part_detail", args=[part.pk])
            )
    elif code[0] == "L":
        loc = Location.objects.filter(code=code).first()
        if loc:
            return HttpResponseRedirect(
                reverse("inventory:location_detail", args=[loc.pk])
            )
    else:
        item = StockItem.objects.filter(code=code).first()
        if item:
            url = reverse("inventory:part_detail", args=[item.part_type_id])
            # `stock` shows the row even when emptied; the fragment never reaches us.
            return HttpResponseRedirect(f"{url}?stock={item.pk}#stock-{item.pk}")
    error = f"Nothing here has the code {code}. Check it against the label."
    return _scan_page(request, error, code, status=404)


def _parse_ids(request: HttpRequest) -> list[int]:
    """Ids from repeated or comma-separated `ids` params; junk ignored, deduped, capped."""
    seen: dict[int, None] = {}
    for raw in request.GET.getlist("ids"):
        for token in raw.split(","):
            token = token.strip()
            if token.isascii() and token.isdigit() and len(token) <= 19:
                seen.setdefault(int(token))
    return list(seen)[:MAX_LABELS]


def _label(request: HttpRequest, obj, title: str, subtitle: str, more: int = 0) -> dict:
    return {
        "title": title,
        "subtitle": subtitle,
        "more": more,
        "code": obj.code,
        "svg": qr_svg(scan_url(request, obj.code), obj.code),
    }


def _part_labels(request: HttpRequest, parts: list[PartType]) -> list[dict]:
    """Each part with the location of its largest stock row, else its category."""
    rows = (
        StockItem.objects.filter(part_type__in=parts, quantity__gt=0)
        .select_related("location")
        .order_by("-quantity", "pk")
    )
    # part id -> {location id: location}, the largest row's location first
    held: dict[int, dict[int, Location]] = {}
    for row in rows:
        held.setdefault(row.part_type_id, {}).setdefault(row.location_id, row.location)
    paths = location_paths([next(iter(locs.values())) for locs in held.values()])

    labels = []
    for part in parts:
        locs = held.get(part.pk)
        if locs:
            # The last two levels: a full path would be cut off before the bin.
            path = paths[next(iter(locs))].split(SEPARATOR)
            where, more = SEPARATOR.join(path[-2:]), len(locs) - 1
        else:
            where, more = part.category.name, 0
        labels.append(_label(request, part, part.name, where, more))
    return labels


def _build_labels(request: HttpRequest, kind: str, ids: list[int]) -> list[dict]:
    queryset = KINDS[kind].objects.filter(pk__in=ids)
    if kind == "part":
        queryset = queryset.select_related("category")
    elif kind == "item":
        queryset = queryset.select_related("part_type", "location")
    objs = sorted(queryset, key=lambda o: ids.index(o.pk))

    if kind == "part":
        return _part_labels(request, objs)
    if kind == "location":
        paths = location_paths(objs)
        return [_label(request, o, o.name, paths[o.pk]) for o in objs]
    paths = location_paths([o.location for o in objs])
    return [_label(request, o, o.part_type.name, paths[o.location_id]) for o in objs]


def _choices(kind: str, ids: list[int]) -> tuple[list[dict], bool]:
    """Up to MAX_LABELS choices plus any other selected ones, and whether more exist."""
    queryset = KINDS[kind].objects.all()
    if kind == "item":
        queryset = queryset.select_related("part_type", "location").order_by("-pk")
    objs = list(queryset[: MAX_LABELS + 1])
    truncated = len(objs) > MAX_LABELS
    objs = objs[:MAX_LABELS]
    # A selected id beyond the list still needs its box, or the next change drops it.
    unlisted = set(ids) - {o.pk for o in objs}
    if unlisted:
        objs += queryset.filter(pk__in=unlisted)

    if kind == "location":
        paths = location_paths(objs)
        return [{"pk": o.pk, "name": paths[o.pk]} for o in objs], truncated
    if kind == "part":
        return [{"pk": o.pk, "name": o.name} for o in objs], truncated
    paths = location_paths([o.location for o in objs])
    return [
        {"pk": o.pk, "name": f"{o.part_type.name} ({paths[o.location_id]}) {o.code}"}
        for o in objs
    ], truncated


@require_GET
def labels(request: HttpRequest) -> HttpResponse:
    kind = request.GET.get("kind", "")
    context = {"kinds": list(KINDS)}
    if kind in KINDS:
        ids = _parse_ids(request)
        choices, truncated = _choices(kind, ids)
        context |= {
            "kind": kind,
            "choices": choices,
            "truncated": truncated,
            "max_labels": MAX_LABELS,
            "selected": set(ids),
            "labels": _build_labels(request, kind, ids),
        }
    return render(request, "inventory/labels/picker.html", context)


@require_GET
def scan(request: HttpRequest) -> HttpResponse:
    """Manual entry without JS: a valid code redirects to the resolver, else an inline error."""
    raw = request.GET.get("code")
    if raw is None:
        return _scan_page(request)
    code = raw.strip().upper()
    if is_valid_code(code):
        return redirect("inventory:resolve", code=code)
    error = (
        "That is not a Hoardware code. Codes have 9 letters and numbers and start with P, L or I."
        if code
        else "Enter the code printed on the label."
    )
    return _scan_page(request, error, raw[:100])
