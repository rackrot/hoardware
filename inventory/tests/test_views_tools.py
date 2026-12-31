"""Maintenance jobs on the tool page: Done, delete and their undo."""

import datetime

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditEvent
from audit.undo import UndoConflict, undo
from inventory.models import MaintenanceLog, MaintenanceTask, TaskSupply
from inventory.services import catalog, stock, tools
from inventory.tests.factories import make_location, make_part
from projects.services import reservations
from projects.tests.helpers import planned, stocked, verify_clean


def make_tool(name: str = "3D printer"):
    part = make_part(name=name, is_tool=True, tracked_individually=True)
    return stock.receive(part, make_location(), 1)


def supply_post(*supplies) -> dict:
    """The formset fields for `(part, amount)` lines."""
    data = {"supply-TOTAL_FORMS": len(supplies), "supply-INITIAL_FORMS": 0}
    for n, (part, amount) in enumerate(supplies):
        data[f"supply-{n}-part"] = part.pk
        data[f"supply-{n}-quantity"] = amount
    return data


@pytest.mark.django_db
def test_done_takes_every_supply_in_one_event_that_one_undo_reverses(client, user):
    client.force_login(user)
    printer = make_tool()
    grease = stocked(8000, name="Grease", unit="g")
    wipes = stocked(6, name="Wipe")
    planned((wipes, 5), name="Shed")
    reservations.reserve(planned((wipes, 5), name="Bench"))
    yesterday = timezone.localdate() - datetime.timedelta(days=1)

    added = client.post(
        reverse("inventory:job_add", args=[printer.part_type_id]),
        {
            "job-name": "Lubricate",
            "job-every_days": "90",
            "job-due_on": yesterday.isoformat(),
            **supply_post((grease, "5"), (wipes, "2")),
        },
    )
    assert added.status_code == 302
    job = MaintenanceTask.objects.get()
    assert "Overdue 1 day" in client.get(reverse("inventory:tool_list")).text
    page = client.get(added.url).text
    assert "Short by 1 pcs" in page  # 5 of the 6 wipes are held
    assert "reserved by Bench (5)" in page

    events = AuditEvent.objects.count()
    today = timezone.localdate()
    done = client.post(
        reverse("inventory:job_done", args=[job.pk]),
        {
            f"done-{job.pk}-amount_{grease.pk}": "5",
            f"done-{job.pk}-amount_{wipes.pk}": "2",
            f"done-{job.pk}-done_on": today.isoformat(),
            f"done-{job.pk}-note": "dry screw",
            f"done-{job.pk}-seen": "0",
        },
        follow=True,
    )

    assert (
        "took 1 pcs of 2 pcs; the rest is reserved by Bench (5)"
        in done.text.replace("\xa0", " ")
    )
    assert AuditEvent.objects.count() == events + 1
    grease.refresh_from_db()
    wipes.refresh_from_db()
    job.refresh_from_db()
    assert (grease.on_hand, wipes.on_hand) == (3000, 5)
    assert job.due_on == today + datetime.timedelta(days=90)
    assert MaintenanceLog.objects.get().used == "Grease 5 g, Wipe 1 pcs"

    undo(AuditEvent.objects.latest("id"))

    grease.refresh_from_db()
    wipes.refresh_from_db()
    job.refresh_from_db()
    assert (grease.on_hand, wipes.on_hand, job.due_on) == (8000, 6, yesterday)
    assert not MaintenanceLog.objects.exists()
    verify_clean()


@pytest.mark.django_db
def test_undoing_a_deleted_job_brings_back_its_supplies_and_history(client, user):
    client.force_login(user)
    printer = make_tool()
    grease = stocked(8000, name="Grease", unit="g")
    job = MaintenanceTask.objects.create(stock_item=printer, name="Lubricate")
    url = reverse("inventory:job_edit", args=[job.pk])
    edited = client.post(
        url,
        {"job-name": "Lubricate rails", "job-due_on": "2026-01-01"}
        | supply_post((grease, "5")),
    )
    assert edited.status_code == 302
    client.post(
        reverse("inventory:job_done", args=[job.pk]),
        {
            f"done-{job.pk}-amount_{grease.pk}": "5",
            f"done-{job.pk}-done_on": "2026-01-02",
            f"done-{job.pk}-seen": "0",
        },
    )
    job.refresh_from_db()
    # A dated one-off job is finished, keeps its date and is no longer due.
    assert (job.finished, job.due_on, job.is_due) == (
        True,
        datetime.date(2026, 1, 1),
        False,
    )
    assert (
        "Finished"
        in client.get(url.replace(url, f"/catalog/parts/{printer.part_type_id}/")).text
    )

    client.post(reverse("inventory:job_delete", args=[job.pk]))
    assert not MaintenanceTask.objects.exists()
    assert not TaskSupply.objects.exists()

    undo(AuditEvent.objects.latest("id"))

    assert MaintenanceTask.objects.get().name == "Lubricate rails"
    assert TaskSupply.objects.get().quantity == 5000
    assert MaintenanceLog.objects.get().used == "Grease 5 g"
    verify_clean()


@pytest.mark.django_db
def test_a_tool_with_two_units_offers_which_one_gets_the_job(client_logged_in):
    printer = make_tool()
    stock.receive(printer.part_type, make_location("Attic"), 1)

    page = client_logged_in.get(
        reverse("inventory:part_detail", args=[printer.part_type_id])
    )

    assert page.status_code == 200
    assert 'name="job-item"' in page.text


@pytest.mark.django_db
def test_submitting_done_twice_takes_the_supplies_once(client_logged_in):
    printer = make_tool()
    grease = stocked(20, name="Grease")
    job = tools.save_job(printer, name="Lube", every_days=90, supplies=[(grease, 5)])
    url = reverse("inventory:job_done", args=[job.pk])
    data = {
        f"done-{job.pk}-amount_{grease.pk}": "5",
        f"done-{job.pk}-done_on": timezone.localdate().isoformat(),
        f"done-{job.pk}-seen": "0",
    }

    client_logged_in.post(url, data)
    again = client_logged_in.post(url, data, follow=True)

    assert "already done since this page was opened" in again.text
    grease.refresh_from_db()
    assert (grease.on_hand, MaintenanceLog.objects.count()) == (15, 1)


@pytest.mark.django_db
def test_a_job_supplys_unit_is_locked_also_for_undo(user):
    printer = make_tool()
    part = make_part(name="Oil")
    catalog.update_part_type(part, unit="g")
    changed = AuditEvent.objects.latest("id")
    tools.save_job(printer, name="Lube", supplies=[(part, 5000)])

    with pytest.raises(catalog.LockedField):
        catalog.update_part_type(part, unit="m")
    with pytest.raises(UndoConflict, match="unit change cannot be undone"):
        undo(changed)


@pytest.mark.django_db
def test_done_amount_typed_as_the_rest_empties_the_stock(
    client_logged_in: Client,
) -> None:
    oil = make_part(unit="fl_oz")
    stock.receive(oil, make_location(), 10_000_000)
    press = make_part(is_tool=True, tracked_individually=True)
    stock.receive(press, make_location(), 1)
    job = tools.save_job(
        press.stock_items.get(), name="Oil", supplies=[(oil, 1_000_000)]
    )

    # 10 fl oz reads as 0.295735 L, which alone converts to 9.99999 fl oz.
    data = {
        "seen": "0",
        "done_on": timezone.localdate().isoformat(),
        f"amount_{oil.pk}": "0.295735",
        f"amount_{oil.pk}_unit": "l",
    }
    client_logged_in.post(
        reverse("inventory:job_done", args=[job.pk]),
        {f"done-{job.pk}-{key}": value for key, value in data.items()},
    )

    assert oil.stock_items.get().quantity == 0
