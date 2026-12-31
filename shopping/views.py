import csv

from django import forms
from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from core.csvsafe import safe_cell
from inventory.models import PartType
from inventory.units import MAX_TOTAL
from projects.models import Project

from . import services

_CSV_HEADER = [
    "category",
    "part",
    "unit",
    "to_buy",
    "supplier_url",
    "estimated_cost",
    "containers",
]


def _rows(
    request: HttpRequest,
) -> tuple[Project | None, bool, list[services.ShoppingRow]]:
    """`(project, filtered, rows)`. A non-numeric id is ignored (unfiltered); a well-formed
    unknown id filters to nothing."""
    raw = request.GET.get("project", "")
    if not (raw.isascii() and raw.isdecimal() and len(raw) <= 18):
        return None, False, services.build()
    project = Project.objects.filter(pk=int(raw)).first()
    return project, True, services.build(project) if project else []


@require_GET
def shopping_list(request: HttpRequest) -> HttpResponse:
    project, filtered, rows = _rows(request)
    return render(
        request,
        "shopping/list.html",
        {
            "rows": rows,
            "project": project,
            "filtered": filtered,
            "total": services.format_micros(services.total_cost_micros(rows)),
            "currency": settings.HOARDWARE_CURRENCY,
        },
    )


class _TickForm(forms.Form):
    amount = forms.IntegerField(min_value=1, max_value=MAX_TOTAL)
    ticked = forms.BooleanField(required=False)


@require_POST
def tick(request: HttpRequest, pk: int) -> HttpResponse:
    part = get_object_or_404(PartType, pk=pk)
    form = _TickForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("Invalid amount.")
    services.set_tick(part, **form.cleaned_data)
    # Without scripts the form reloads the list; htmx ignores the page it lands on.
    query = request.GET.urlencode()
    return redirect(reverse("shopping:list") + (f"?{query}" if query else ""))


@require_GET
def export(request: HttpRequest) -> HttpResponse:
    _, _, rows = _rows(request)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="shopping.csv"'
    response.write("\ufeff")  # BOM so Excel reads UTF-8
    writer = csv.writer(response)
    writer.writerow(_CSV_HEADER)
    for row in rows:
        part, cost = row.part, row.estimated_cost_display
        writer.writerow(
            [
                safe_cell(part.category.name),
                safe_cell(part.name),
                part.unit,
                row.to_buy_display,  # numeric text built here, not user input
                safe_cell(row.supplier_url) if row.supplier_url else "",
                "" if cost is None else cost,
                "" if row.containers is None else row.containers,
            ]
        )
    return response
