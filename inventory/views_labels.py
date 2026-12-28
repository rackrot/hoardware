"""QR labels and scan (PLAN S13). Read-only: nothing here changes state."""

from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from inventory.labels import is_valid_code, location_paths, qr_svg, scan_url
from inventory.models import Location, PartType, StockItem

MAX_LABELS = 200
KINDS = {"location": Location, "part": PartType, "item": StockItem}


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
    raise Http404


def _parse_ids(request: HttpRequest) -> list[int]:
    """Ids from repeated or comma-separated `ids` params; junk ignored, deduped, capped."""
    seen: dict[int, None] = {}
    for raw in request.GET.getlist("ids"):
        for token in raw.split(","):
            token = token.strip()
            if token.isascii() and token.isdigit() and len(token) <= 19:
                seen.setdefault(int(token))
    return list(seen)[:MAX_LABELS]


def _label(request: HttpRequest, obj, title: str, subtitle: str) -> dict:
    return {
        "title": title,
        "subtitle": subtitle,
        "code": obj.code,
        "svg": qr_svg(scan_url(request, obj.code)),
    }


def _build_labels(request: HttpRequest, kind: str, ids: list[int]) -> list[dict]:
    queryset = KINDS[kind].objects.filter(pk__in=ids)
    if kind == "part":
        queryset = queryset.select_related("category")
    elif kind == "item":
        queryset = queryset.select_related("part_type", "location")
    objs = sorted(queryset, key=lambda o: ids.index(o.pk))

    if kind == "part":
        return [_label(request, o, o.name, o.category.name) for o in objs]
    if kind == "location":
        paths = location_paths(objs)
        return [_label(request, o, o.name, paths[o.pk]) for o in objs]
    paths = location_paths([o.location for o in objs])
    return [_label(request, o, o.part_type.name, paths[o.location_id]) for o in objs]


def _choices(kind: str) -> tuple[list[dict], bool]:
    """Up to MAX_LABELS choices, and whether more exist."""
    rows = _choice_rows(kind)
    return rows[:MAX_LABELS], len(rows) > MAX_LABELS


def _choice_rows(kind: str) -> list[dict]:
    if kind == "location":
        locs = list(Location.objects.all()[: MAX_LABELS + 1])
        paths = location_paths(locs)
        return [{"pk": o.pk, "name": paths[o.pk]} for o in locs]
    if kind == "part":
        return [
            {"pk": o.pk, "name": o.name}
            for o in PartType.objects.all()[: MAX_LABELS + 1]
        ]
    items = StockItem.objects.select_related("part_type", "location").order_by("-pk")
    items = list(items[: MAX_LABELS + 1])
    paths = location_paths([o.location for o in items])
    return [
        {"pk": o.pk, "name": f"{o.part_type.name} ({paths[o.location_id]})"}
        for o in items
    ]


@require_GET
def labels(request: HttpRequest) -> HttpResponse:
    kind = request.GET.get("kind", "")
    if kind not in KINDS:
        return render(request, "inventory/labels/picker.html", {"kinds": list(KINDS)})
    ids = _parse_ids(request)
    if not ids:
        choices, truncated = _choices(kind)
        context = {
            "kind": kind,
            "choices": choices,
            "truncated": truncated,
            "max_labels": MAX_LABELS,
            "kinds": list(KINDS),
        }
        return render(request, "inventory/labels/picker.html", context)
    context = {"labels": _build_labels(request, kind, ids), "kind": kind}
    return render(request, "inventory/labels/sheet.html", context)


@require_GET
def scan(request: HttpRequest) -> HttpResponse:
    """Manual entry without JS: a valid code redirects to the resolver, else an inline error."""
    raw = request.GET.get("code")
    if raw is None:
        return render(request, "inventory/labels/scan.html")
    code = raw.strip().upper()
    if is_valid_code(code):
        return redirect("inventory:resolve", code=code)
    context = {"error": "That is not a Hoardware label code.", "entered": raw[:100]}
    return render(request, "inventory/labels/scan.html", context)
