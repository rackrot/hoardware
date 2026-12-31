"""Shopping list: computed shortfalls, the read-only views and the CSV export."""

import csv
import io
import re

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from audit.context import ActorContext, use_actor
from audit.models import AuditEvent
from audit.undo import undo
from inventory.models import MaintenanceTask, TaskSupply
from inventory.services import catalog, stock
from inventory.tests.factories import (
    make_category,
    make_location,
    make_part,
    make_stock,
)
from projects.models import Project
from projects.services import projects as project_service
from projects.services import reservations
from projects.tests.helpers import planned, stocked
from shopping import services
from shopping.models import ShoppingTick


def to_buy(project=None) -> dict[int, int]:
    return {row.part.pk: row.to_buy for row in services.build(project)}


@pytest.mark.django_db
def test_demand_from_two_projects_is_summed_against_stock():
    part = stocked(5)
    planned((part, 4), name="A")
    planned((part, 6), name="B")
    row = services.build()[0]
    assert row.to_buy == 5  # 10 needed, 5 available
    assert {(r.project.name, r.amount) for r in row.reasons} == {("A", 4), ("B", 6)}


@pytest.mark.django_db
def test_own_hold_is_not_double_counted():
    part = stocked(5)
    project = planned((part, 8))
    reservations.reserve(project)  # holds 5; 3 still unheld; available now 0
    assert to_buy() == {part.pk: 3}
    other = stocked(10)
    held = planned((other, 10), name="Held")
    reservations.reserve(held)
    assert other.pk not in to_buy()


@pytest.mark.django_db
def test_another_projects_hold_reduces_availability():
    part = stocked(10)
    planned((part, 10), name="Holder")
    reservations.reserve(Project.objects.get(name="Holder"))
    planned((part, 4), name="Other")
    assert to_buy() == {part.pk: 4}


@pytest.mark.django_db
def test_minimum_stock_adds_the_gap_and_is_omitted_when_met():
    low = stocked(2, min_stock=10)
    met = stocked(10, min_stock=10)
    no_min = make_part()
    result = to_buy()
    assert result == {low.pk: 8}
    assert met.pk not in result and no_min.pk not in result
    row = services.build()[0]
    assert [(r.project, r.amount) for r in row.reasons] == [
        (None, 10)
    ]  # the minimum itself; available 2 is subtracted


@pytest.mark.django_db
def test_demand_and_minimum_combine():
    part = stocked(5, min_stock=3)
    planned((part, 4))  # available 5, demand 4, minimum 3 -> 4 + 3 - 5
    row = services.build()[0]
    assert row.to_buy == 2
    assert sorted((r.project is None, r.amount) for r in row.reasons) == [
        (False, 4),
        (True, 3),
    ]
    assert (row.in_stock, row.available) == (5, 5)


@pytest.mark.django_db
def test_only_open_projects_count():
    part = make_part()
    done = planned((part, 3), name="Done")
    planned((part, 2), name="Gone")
    project_service.set_status(Project.objects.get(name="Gone"), "cancelled")
    project_service.set_status(done, "active")
    assert to_buy() == {part.pk: 3}
    project_service.set_status(done, "cancelled")
    assert to_buy() == {}


@pytest.mark.django_db
def test_project_filter_restricts_demand_and_omits_minimum():
    shared = stocked(1)
    low = make_part(min_stock=5)
    a = planned((shared, 4), name="A")
    planned((shared, 10), name="B")
    assert to_buy(a) == {shared.pk: 3}
    assert low.pk not in to_buy(a)
    assert low.pk in to_buy()


@pytest.mark.django_db
def test_cost_uses_price_per_display_unit():
    wire = make_part(unit="m", price_micros=2_500_000)  # 2.50 per metre
    planned((wire, 1500))  # 1.5 m
    row = services.build()[0]
    assert row.to_buy_display == "1.5"
    assert row.estimated_cost_micros == 3_750_000
    assert services.format_micros(services.total_cost_micros([row])) == "3.75"
    unpriced = make_part()
    planned((unpriced, 2), name="P2")
    rows = {r.part.pk: r for r in services.build()}
    assert rows[unpriced.pk].estimated_cost_micros is None


@pytest.mark.django_db
def test_containers_are_bought_whole(client_logged_in):
    ounce = 10**6
    oil = make_part(
        unit="fl_oz",
        tracked_individually=True,
        container="bottle",
        container_size=24 * ounce,
        price_micros=500_000,  # 0.50 per fl oz
    )
    planned((oil, 25 * ounce))

    html = client_logged_in.get(reverse("shopping:list")).content.decode()
    assert "2 bottles (48 fl oz)" in html
    [row] = services.build()
    assert row.estimated_cost_display == "24.00"
    body = client_logged_in.get(reverse("shopping:export")).content.decode("utf-8-sig")
    exported = list(csv.DictReader(io.StringIO(body)))[0]
    assert (exported["to_buy"], exported["containers"]) == ("25", "2")


@pytest.mark.django_db
def test_a_new_container_size_clears_the_tick_also_through_undo():
    part = make_part(tracked_individually=True, unit="ml", container_size=500)
    planned((part, 900))
    services.set_tick(part, 900, ticked=True)

    catalog.update_part_type(part, container_size=300)  # 2 to buy becomes 3
    assert not ShoppingTick.objects.exists()

    services.set_tick(part, 900, ticked=True)
    undo(AuditEvent.objects.filter(action="part.update").latest("id"))
    assert not ShoppingTick.objects.exists()


@pytest.mark.django_db
def test_query_count_is_bounded_for_many_parts(django_assert_max_num_queries):
    category = make_category()
    parts = [make_part(category=category, min_stock=3) for _ in range(50)]
    planned(*[(p, 2) for p in parts], name="Big")
    with django_assert_max_num_queries(3):
        rows = services.build()
        for row in rows:  # what the templates read
            _ = (row.part.category.name, row.to_buy_display, row.estimated_cost_display)
    assert len(rows) == 50


@pytest.mark.django_db
def test_anonymous_is_redirected(client):
    for name in ("list", "export"):
        response = client.get(reverse(f"shopping:{name}"))
        assert response.status_code == 302
        assert "/accounts/login/" in response["Location"]


@pytest.mark.django_db
def test_page_lists_rows_and_total_and_writes_nothing(client_logged_in):
    part = make_part(
        unit="g", price_micros=1_000_000, supplier_url="https://shop.example/p"
    )
    planned((part, 2500))
    events = AuditEvent.objects.count()
    response = client_logged_in.get(reverse("shopping:list"))
    html = response.content.decode()
    assert response.status_code == 200
    assert html.count('data-testid="shopping-row"') == 1
    assert 'href="https://shop.example/p"' in html
    assert "2.50" in html
    assert AuditEvent.objects.count() == events


@pytest.mark.django_db
def test_page_project_filter_and_bad_params_do_not_error(client_logged_in):
    part = make_part()
    project = planned((part, 2), name="Mine")
    planned((make_part(), 1), name="Other")
    url = reverse("shopping:list")
    ok = client_logged_in.get(url, {"project": project.pk}).content.decode()
    assert ok.count('data-testid="shopping-row"') == 1
    unknown = client_logged_in.get(url, {"project": 999999}).content.decode()
    assert 'data-testid="shopping-row"' not in unknown
    for bad in ("abc", "-1", "1.5", "", "९", "9" * 40, " 1"):
        assert client_logged_in.get(url, {"project": bad}).status_code == 200
        assert (
            client_logged_in.get(
                reverse("shopping:export"), {"project": bad}
            ).status_code
            == 200
        )
    assert client_logged_in.get(url + "?project=1&project=x").status_code == 200
    assert client_logged_in.post(url).status_code == 405


@pytest.mark.django_db
def test_csv_export_guards_formulas_and_keeps_numbers_raw(client_logged_in):
    category = make_category(name="=cmd")
    part = make_part(
        category=category,
        name="-evil",
        unit="g",
        price_micros=2_000_000,
        supplier_url="https://shop.example/x",
    )
    planned((part, 1500))
    response = client_logged_in.get(reverse("shopping:export"))
    assert response["Content-Type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert rows[0][0] == "category"
    cat, name, unit, qty, url, cost, containers = rows[1]
    assert (cat, name) == ("'=cmd", "'-evil")
    assert (unit, qty, url, cost) == ("g", "1.5", "https://shop.example/x", "3.00")
    assert containers == ""


@pytest.mark.django_db
def test_csv_export_respects_project_filter(client_logged_in):
    a = planned((make_part(name="Only A"), 1), name="A")
    planned((make_part(name="Only B"), 1), name="B")
    response = client_logged_in.get(reverse("shopping:export"), {"project": a.pk})
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert [r[1] for r in rows[1:]] == ["Only A"]


@pytest.mark.django_db
def test_order_is_case_insensitive_by_category_then_part():
    zed, alpha = make_category(name="zed"), make_category(name="Alpha")
    parts = [
        make_part(category=zed, name="apple"),
        make_part(category=alpha, name="banana"),
        make_part(category=alpha, name="Apple"),
        make_part(category=alpha, name="cherry"),
    ]
    planned(*[(p, 1) for p in parts])
    assert [r.part.name for r in services.build()] == [
        "Apple",
        "banana",
        "cherry",
        "apple",
    ]


@pytest.mark.django_db
def test_tracked_part_counts_instances_as_stock():
    part = make_part(tracked_individually=True)
    make_stock(part, quantity=1)  # bypasses services, so sync the cached counters
    part.on_hand = 1
    part.save(update_fields=["on_hand"])
    planned((part, 3))
    assert to_buy() == {part.pk: 2}


@pytest.mark.django_db
def test_non_http_supplier_url_is_not_offered(client_logged_in):
    part = make_part(supplier_url="javascript:alert(1)")
    planned((part, 1))
    assert services.build()[0].supplier_url is None
    html = client_logged_in.get(reverse("shopping:list")).content.decode()
    assert 'data-testid="shopping-supplier"' not in html
    csv_text = client_logged_in.get(reverse("shopping:export")).content.decode()
    assert "javascript" not in csv_text


@pytest.mark.django_db
def test_export_starts_with_bom(client_logged_in):
    planned((make_part(name="Café"), 1))
    body = client_logged_in.get(reverse("shopping:export")).content
    assert body.startswith(b"\xef\xbb\xbf")
    assert "Café" in body.decode("utf-8-sig")


@pytest.mark.django_db
def test_requests_have_bounded_queries(client_logged_in, django_assert_max_num_queries):
    category = make_category()
    parts = [
        make_part(category=category, min_stock=3, supplier_url="https://x.example/")
        for _ in range(50)
    ]
    planned(*[(p, 2) for p in parts], name="Big")
    for name, rows_marker in (
        ("list", 'data-testid="shopping-row"'),
        ("export", "https://x.example/"),
    ):
        with django_assert_max_num_queries(8):  # session + user + the two build queries
            response = client_logged_in.get(reverse(f"shopping:{name}"))
        assert response.content.decode().count(rows_marker) >= 50


def tick(client, part, amount, *, ticked=True):
    data = {"amount": amount} | ({"ticked": "on"} if ticked else {})
    return client.post(reverse("shopping:tick", args=[part.pk]), data)


def shown_ticked(client, part) -> bool:
    html = client.get(reverse("shopping:list")).content.decode()
    box = re.search(rf'<input[^>]*id="tick-{part.pk}"[^>]*>', html)
    assert box, "part is not listed"
    return " checked" in box[0]


@pytest.mark.django_db
def test_tick_survives_reload_is_unaudited_and_refused_read_only(client_logged_in):
    part = make_part()
    planned((part, 5))
    events = AuditEvent.objects.count()
    assert not shown_ticked(client_logged_in, part)
    assert tick(client_logged_in, part, 5).status_code == 302
    assert shown_ticked(client_logged_in, part)
    assert AuditEvent.objects.count() == events
    read_only = ActorContext(None, "bot", None, "", "mcp", True)
    with use_actor(read_only), pytest.raises(PermissionDenied):
        services.set_tick(part, 5, ticked=False)
    assert shown_ticked(client_logged_in, part)
    tick(client_logged_in, part, 5, ticked=False)
    assert not shown_ticked(client_logged_in, part)


@pytest.mark.django_db
def test_rising_demand_unticks(client_logged_in):
    part = make_part()
    planned((part, 5), name="First")
    tick(client_logged_in, part, 5)
    planned((part, 1), name="Second")
    assert not shown_ticked(client_logged_in, part)


@pytest.mark.django_db
def test_receiving_stock_clears_the_tick(client_logged_in):
    part = make_part()
    planned((part, 5))
    tick(client_logged_in, part, 5)
    stock.receive(part, make_location(), 1)  # still 4 to buy, less than ticked
    received = AuditEvent.objects.latest("id")
    assert not shown_ticked(client_logged_in, part)
    tick(client_logged_in, part, 4)
    undo(received)  # stock leaving again keeps the newer tick row
    assert not shown_ticked(client_logged_in, part)  # 5 to buy, 4 ticked


@pytest.mark.django_db
def test_a_tick_does_not_block_undoing_the_part_it_sits_on():
    part = catalog.create_part_type(make_category(), "Washer", "count", {})
    created = AuditEvent.objects.latest("id")
    services.set_tick(part, 5, ticked=True)
    undo(created)
    assert not ShoppingTick.objects.exists()


@pytest.mark.django_db
def test_reason_amounts_carry_their_unit():
    planned((make_part(unit="g", min_stock=2000), 1500))
    assert [r.amount_display for r in services.build()[0].reasons] == ["1.5 g", "2 g"]


@pytest.mark.django_db
def test_tick_stores_no_more_than_is_to_buy_and_ignores_unlisted_parts(
    client_logged_in,
):
    part = make_part()
    planned((part, 5))
    tick(client_logged_in, part, 500)
    assert ShoppingTick.objects.get(part=part).amount == 5
    unlisted = make_part()
    tick(client_logged_in, unlisted, 3)
    assert not ShoppingTick.objects.filter(part=unlisted).exists()


@pytest.mark.django_db
def test_jobs_need_their_largest_amount_not_the_sum_and_skip_written_off_tools(
    client_logged_in,
):
    grease = stocked(2, name="Grease")
    printer = make_part(name="Printer", is_tool=True, tracked_individually=True)
    lathe = make_part(name="Lathe", is_tool=True, tracked_individually=True)
    rows = {tool: make_stock(tool, is_instance=True) for tool in (printer, lathe)}
    for tool, amount in ((printer, 5), (printer, 7), (lathe, 9)):
        job = MaintenanceTask.objects.create(
            stock_item=rows[tool], name=f"Lube {amount}"
        )
        TaskSupply.objects.create(task=job, part=grease, quantity=amount)
    lathe.stock_items.update(quantity=0)  # written off

    [row] = services.build()

    assert (row.part.pk, row.to_buy) == (grease.pk, 5)  # 7 - 2
    assert [(r.job.name, r.amount) for r in row.reasons] == [("Lube 7", 7)]
    text = client_logged_in.get(reverse("shopping:list")).text
    assert "Lube 7" in text
    assert "Lube 9" not in text
