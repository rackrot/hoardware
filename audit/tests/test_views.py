"""Audit list, detail and undo views (PLAN S14)."""

import re
from datetime import datetime
from unittest import mock

import pytest
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditEvent
from inventory.models import StockItem
from inventory.services import catalog, stock
from projects.tests.helpers import counters, stocked, verify_clean

pytestmark = pytest.mark.django_db


def make_event(action: str, source: str = "web", at: datetime | None = None, **kw):
    return AuditEvent.objects.create(
        action=action, source=source, at=at or timezone.now(), **kw
    )


def listed(client: Client, **params) -> list[int]:
    response = client.get(reverse("audit:list"), params)
    assert response.status_code == 200
    return [e.pk for e in response.context["page"].object_list]


def adjusted_part(client: Client | None = None):
    part = stocked(10)
    stock.adjust(StockItem.objects.get(part_type=part), -4)
    return part, AuditEvent.objects.latest("id")


def test_pages_require_login(client: Client) -> None:
    event = make_event("stock.adjust")

    for url in (
        reverse("audit:list"),
        reverse("audit:detail", args=[event.pk]),
    ):
        response = client.get(url)
        assert response.status_code == 302
        assert response["Location"].startswith("/accounts/login/")
    response = client.post(reverse("audit:undo", args=[event.pk]))
    assert response.status_code == 302
    assert response["Location"].startswith("/accounts/login/")


def test_filters_narrow_by_source_action_prefix_and_date(client_logged_in) -> None:
    day = timezone.make_aware(datetime(2026, 3, 10, 23, 30))
    old_web = make_event("stock.adjust", "web", at=day)
    mcp = make_event("project.reserve", "mcp", at=day)
    recent = make_event("project.complete", "web")

    assert set(listed(client_logged_in)) == {old_web.pk, mcp.pk, recent.pk}
    assert set(listed(client_logged_in, source="mcp")) == {mcp.pk}
    assert set(listed(client_logged_in, action="project.")) == {mcp.pk, recent.pk}
    assert set(listed(client_logged_in, action="stock.")) == {old_web.pk}
    # the end date includes the whole day, late evening too
    one_day = {"date_after": "2026-03-10", "date_before": "2026-03-10"}
    assert set(listed(client_logged_in, **one_day)) == {old_web.pk, mcp.pk}
    assert (
        listed(client_logged_in, date_after="2026-03-11", date_before="2026-03-12")
        == []
    )


def test_filters_narrow_by_user_and_model(client_logged_in, user) -> None:
    other = make_event("stock.adjust")
    mine = make_event("stock.adjust", user=user)
    _, adjust = adjusted_part()

    assert listed(client_logged_in, user=user.pk) == [mine.pk]
    by_model = listed(client_logged_in, model="inventory.StockItem")
    assert adjust.pk in by_model
    assert other.pk not in by_model and mine.pk not in by_model


def test_list_is_paginated_and_an_invalid_filter_is_not_an_error(
    client_logged_in,
) -> None:
    for i in range(51):
        make_event(f"x.{i}")

    assert len(listed(client_logged_in)) == 50
    assert len(listed(client_logged_in, page=2)) == 1
    assert len(listed(client_logged_in, page="nonsense")) == 50
    response = client_logged_in.get(reverse("audit:list"), {"source": "bogus"})
    assert response.status_code == 200


def test_detail_shows_before_and_after_for_each_change(client_logged_in) -> None:
    _, event = adjusted_part()

    response = client_logged_in.get(reverse("audit:detail", args=[event.pk]))

    assert response.status_code == 200
    rows = {
        (c["change"].model, r["field"]): (r["before"], r["after"])
        for c in response.context["changes"]
        for r in c["rows"]
    }
    assert rows[("inventory.StockItem", "quantity")] == ("10", "6")
    assert rows[("inventory.PartType", "on_hand")] == ("10", "6")


def test_detail_tells_absent_null_and_empty_apart(client_logged_in) -> None:
    catalog.create_part_type(catalog.create_category("Bits"), "Peg", "count", {})
    event = AuditEvent.objects.order_by("-pk")[0]

    html = client_logged_in.get(reverse("audit:detail", args=[event.pk])).content

    def cells(field: str) -> list[str]:
        row = html.decode().split(f'class="hw-data">{field}</th>')[1].split("</tr>")[0]
        return re.findall(r'<td role="cell" data-label="\w+">(.*?)</td>', row)

    absent = '<span class="hw-muted">n/a</span>'
    assert cells("min_stock") == [absent, '<span class="hw-muted">Not set</span>']
    assert cells("notes") == [absent, "<ins></ins>"]


def test_detail_of_a_missing_event_is_404(client_logged_in) -> None:
    assert client_logged_in.get(reverse("audit:detail", args=[999])).status_code == 404
    assert client_logged_in.post(reverse("audit:undo", args=[999])).status_code == 404


def test_undo_is_post_only(client_logged_in) -> None:
    part, event = adjusted_part()

    response = client_logged_in.get(reverse("audit:undo", args=[event.pk]))

    assert response.status_code == 405
    assert counters(part) == (6, 0)


def test_undo_post_requires_a_csrf_token(user) -> None:
    part, event = adjusted_part()
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)

    response = client.post(reverse("audit:undo", args=[event.pk]))

    assert response.status_code == 403
    assert counters(part) == (6, 0)


def test_undo_post_reverts_and_redirects_to_the_undo_event(
    client_logged_in, user
) -> None:
    part, event = adjusted_part()

    response = client_logged_in.post(reverse("audit:undo", args=[event.pk]))

    event.refresh_from_db()
    assert response.status_code == 302
    assert response["Location"] == reverse("audit:detail", args=[event.undone_by_id])
    assert counters(part) == (10, 0)
    # the web actor is recorded on the undo event
    assert (event.undone_by.username, event.undone_by.source) == ("maker", "web")
    verify_clean()


def test_second_undo_post_changes_nothing_and_is_not_an_error(client_logged_in) -> None:
    part, event = adjusted_part()
    client_logged_in.post(reverse("audit:undo", args=[event.pk]))
    events_before = AuditEvent.objects.count()

    response = client_logged_in.post(reverse("audit:undo", args=[event.pk]))

    assert response.status_code == 302
    assert AuditEvent.objects.count() == events_before
    assert counters(part) == (10, 0)


def test_undo_conflict_is_a_409_with_the_rows_and_changes_nothing(
    client_logged_in,
) -> None:
    part = stocked(10)
    item = StockItem.objects.get(part_type=part)
    stock.adjust(item, 5)
    event = AuditEvent.objects.latest("id")
    stock.adjust(item, -12)
    events_before = AuditEvent.objects.count()

    response = client_logged_in.post(reverse("audit:undo", args=[event.pk]))

    assert response.status_code == 409
    assert response.context["conflicts"]
    assert counters(part) == (3, 0)
    assert AuditEvent.objects.count() == events_before


def test_read_only_refusal_is_a_403_and_a_busy_database_a_503(client_logged_in) -> None:
    _, event = adjusted_part()
    url = reverse("audit:undo", args=[event.pk])

    with mock.patch("audit.views.undo", side_effect=PermissionDenied):
        assert client_logged_in.post(url).status_code == 403
    with mock.patch(
        "audit.views.undo", side_effect=OperationalError("database is locked")
    ):
        assert client_logged_in.post(url).status_code == 503


def test_other_database_errors_are_not_reported_as_busy(client_logged_in) -> None:
    _, event = adjusted_part()

    with (
        mock.patch("audit.views.undo", side_effect=OperationalError("no such table")),
        pytest.raises(OperationalError),
    ):
        client_logged_in.post(reverse("audit:undo", args=[event.pk]))


def test_filter_form_labels_the_date_inputs_and_model_filter(client_logged_in) -> None:
    response = client_logged_in.get(reverse("audit:list"))

    form = response.context["filter"].form
    widgets = form.fields["date"].widget.widgets
    assert [(w.input_type, w.attrs["aria-label"]) for w in widgets] == [
        ("date", "From"),
        ("date", "To"),
    ]
    assert form.fields["model"].label == "Model"
