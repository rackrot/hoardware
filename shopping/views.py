import csv

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from core.csvsafe import safe_cell
from projects.models import Project

from . import services

_CSV_HEADER = ["category", "part", "unit", "to_buy", "supplier_url", "estimated_cost"]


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
            ]
        )
    return response
