"""The Tools page. A tool's own page is the part page (`views_catalog.part_detail`)."""

from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from inventory.labels import location_paths
from inventory.models import PartType, StockItem
from inventory.views_catalog import PAGE_SIZE, _place, busy_503, part_row


@busy_503
def tool_list(request: HttpRequest) -> HttpResponse:
    # An emptied individual row stays: it is still that tool's home.
    stocked = StockItem.objects.exclude(quantity=0, is_instance=False).select_related(
        "location"
    )
    tools = (
        PartType.objects.filter(is_tool=True)
        .select_related("category")
        .prefetch_related(
            "photos",
            Prefetch("stock_items", stocked.order_by("-quantity", "id"), "stocked"),
        )
    )
    page = Paginator(tools, PAGE_SIZE).get_page(request.GET.get("page"))
    paths = location_paths(
        [item.location for p in page.object_list for item in p.stocked]
    )
    rows = [part_row(p) | {"place": _place(p, paths)} for p in page.object_list]
    return render(request, "inventory/tools/list.html", {"page": page, "rows": rows})
