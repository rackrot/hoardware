"""Tool behavior through the real SDK dispatch (argument validation, errors), real services
and a real database. Tools run in a worker thread, so these use a transactional test DB."""

import asyncio
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import time
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError, connection
from django.test import Client
from django.utils import timezone
from mcp.server.mcpserver.exceptions import ToolError

from accounts.models import ApiToken
from accounts.tokens import create_token, revoke, verify
from audit.context import SYSTEM_ACTOR, use_actor
from audit.models import AuditChange, AuditEvent
from audit.undo import undo
from core.views import low_stock_parts
from inventory import csvio
from inventory.filters import PartTypeFilter
from inventory.models import (
    AttributeDefinition,
    Category,
    Checkout,
    Location,
    MaintenanceLog,
    MaintenanceTask,
    PartPhoto,
    PartType,
    StockItem,
)
from inventory.services import catalog, stock, tools
from inventory.services import photos as photo_service
from inventory.tests.factories import (
    make_category,
    make_location,
    make_part,
    make_photo,
)
from inventory.tests.test_photo_processing import image_bytes
from inventory.views_catalog import part_row
from mcp_endpoint.server import server
from mcp_endpoint.tests.conftest import PHOTO_URL
from projects.models import Project, ProjectLine
from projects.services import projects as project_service
from projects.services import reservations
from projects.services.projects import ProjectError
from projects.tests.helpers import planned, stocked, verify_clean
from shopping.models import ShoppingTick

pytestmark = pytest.mark.django_db(transaction=True)


def call(tool_name: str, /, **arguments) -> dict:
    result = asyncio.run(server.call_tool(tool_name, arguments))
    return json.loads(result.content[0].text)


def tool_error(tool_name: str, /, **arguments) -> str:
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.call_tool(tool_name, arguments))
    return str(caught.value)


def tool_infos() -> list:
    return asyncio.run(server.list_tools())


@pytest.fixture
def token(user):
    return create_token(user, "claude")


@pytest.fixture(autouse=True)
def as_mcp(token):
    """Bind the real actor a valid token verifies to, as the ASGI wrapper does."""
    with use_actor(verify(token[1])):
        yield


@pytest.fixture
def readonly_token(user):
    return create_token(user, "viewer", read_only=True)


def snapshot() -> tuple[int, int]:
    return AuditEvent.objects.count(), PartType.objects.count()


def last_event() -> AuditEvent:
    return AuditEvent.objects.latest("id")


def counters(part: PartType) -> tuple[int, int]:
    part.refresh_from_db()
    return part.on_hand, part.reserved


# --- read tools --------------------------------------------------------------------


def test_search_parts_filters_and_reports_exact_quantities() -> None:
    cat = make_category("Fasteners")
    screws = make_part(cat, "M3 screw", min_stock=100)
    wire = make_part(make_category("Cable"), "Hookup wire", unit="m")
    stock.receive(screws, make_location("Bin A"), 40)
    stock.receive(wire, make_location("Spool rack"), 1500)  # 1.5 m

    found = call("search_parts", query="m3 SCREW")["parts"]
    assert [p["name"] for p in found] == ["M3 screw"]
    assert found[0]["on_hand"] == {"amount": "40", "unit": "count"}
    assert found[0]["low_stock"] is True

    wire_row = call("search_parts", category="cable")["parts"][0]
    assert wire_row["on_hand"] == {"amount": "1.5", "unit": "m"}
    assert [p["id"] for p in call("search_parts", low_stock_only=True)["parts"]] == [
        screws.pk
    ]


def test_a_tool_is_searched_as_a_tool_and_refused_on_a_bom() -> None:
    drill = make_part(name="Drill", is_tool=True)
    stock.receive(drill, make_location("Wall rack"), 1)
    refused = "is a tool"

    assert call("search_parts")["parts"] == []
    [found] = call("search_tools")["tools"]
    assert found["stock"][0]["location"]["full_name"] == "Wall rack"
    lines = [{"part_id": drill.pk, "quantity": 1}]
    assert refused in tool_error("create_project", name="Shed", lines=lines)
    assert not Project.objects.exists()
    with pytest.raises(ProjectError, match=refused):
        project_service.set_line(planned(), drill, 1)


def test_search_parts_location_includes_sublocations() -> None:
    shelf = make_location("Shelf")
    bin_ = make_location("Bin", shelf)
    inside, elsewhere = make_part(), make_part()
    stock.receive(inside, bin_, 1)
    stock.receive(elsewhere, make_location("Other"), 1)

    found = call("search_parts", location_id=shelf.pk)["parts"]
    assert [p["id"] for p in found] == [inside.pk]
    assert "No location with id" in tool_error("search_parts", location_id=999999)


def test_list_tools_default_to_25_and_cap_at_100() -> None:
    for _ in range(30):
        make_part()
    result = call("search_parts")
    assert len(result["parts"]) == 25 and result["truncated"] is True
    assert len(call("search_parts", limit=30)["parts"]) == 30
    for bad in (0, 101, -1, "5", 2.5, True):
        assert "limit" in tool_error("search_parts", limit=bad)


def test_ids_are_validated() -> None:
    for bad in (0, -3, "7", 1.5, True, None):
        assert "part_id" in tool_error("get_part", part_id=bad)
    assert "No part with id 999999." in tool_error("get_part", part_id=999999)
    assert "part_id" in tool_error("get_part")  # missing argument
    assert "limit" in tool_error("recent_changes", limit="lots")


def test_unknown_tool_and_unexpected_arguments_are_rejected() -> None:
    assert "nope" in tool_error("nope")
    message = tool_error("get_part", part_id=1, junk=True)
    assert "junk" in message


def test_low_stock_flags_below_min_stock_and_never_flags_null() -> None:
    cat = make_category()
    below = stocked(5, category=cat, name="below", min_stock=10)
    stocked(10, category=cat, name="at minimum", min_stock=10)
    stocked(1, category=cat, name="no minimum")
    make_part(cat, "zero min", min_stock=0)

    parts = call("low_stock")["parts"]
    assert [p["id"] for p in parts] == [below.pk]
    assert parts[0]["gap"] == {"amount": "5", "unit": "count"}


def test_reserving_below_the_minimum_flags_the_part_everywhere() -> None:
    part = stocked(10, min_stock=5)
    project = planned((part, 8))
    assert low_stock_parts() == []

    reservations.reserve(project)
    part.refresh_from_db()

    assert [row["part"].pk for row in low_stock_parts()] == [part.pk]
    assert set(PartTypeFilter({"low_stock": "on"}, PartType.objects.all()).qs) == {part}
    assert part_row(part)["low"] is True
    listed = call("low_stock")["parts"]
    assert [p["id"] for p in listed] == [part.pk]
    assert listed[0]["gap"]["amount"] == "3"
    assert listed[0]["low_stock"] is True
    assert call("search_parts", low_stock_only=True)["parts"][0]["id"] == part.pk


def test_get_part_lists_live_photo_metadata_only_and_hides_storage_names() -> None:
    part = make_part()
    primary = make_photo(part, is_primary=True, caption="front", position=0)
    second = make_photo(part, position=1)
    make_photo(part, position=2, removed_at=timezone.now())

    result = call("get_part", part_id=part.pk)

    assert result["photos"] == [
        {
            "id": primary.pk,
            "caption": "front",
            "is_primary": True,
            "width": 1,
            "height": 1,
            "path": f"/photos/{primary.pk}/",
        },
        {
            "id": second.pk,
            "caption": "",
            "is_primary": False,
            "width": 1,
            "height": 1,
            "path": f"/photos/{second.pk}/",
        },
    ]
    text = json.dumps(result)
    for photo in PartPhoto.objects.all():
        assert photo.file.name not in text
        assert photo.thumb.name not in text
        assert photo.sha256 not in text


def test_get_part_shows_stock_holds_and_only_visible_attributes() -> None:
    cat = catalog.create_category("Resistors")
    catalog.add_attribute(cat, "ohms", "Ohms", "integer")
    part = catalog.create_part_type(cat, "10k", "count", {"ohms": 10000})
    catalog.update_part_type(part)
    PartType.objects.filter(pk=part.pk).update(attributes={"ohms": 10000, "old": "x"})
    lot = stock.receive(part, make_location("Drawer"), 20)
    project = planned((part, 8), name="Amp")
    reservations.reserve(project)

    result = call("get_part", part_id=part.pk)

    assert result["attributes"] == {"ohms": 10000}
    assert [s["id"] for s in result["stock"]] == [lot.pk]
    assert result["stock"][0]["quantity"]["amount"] == "20"
    assert result["held_by"][0]["project"] == "Amp"
    assert result["held_by"][0]["reserved"]["amount"] == "8"
    assert result["available"]["amount"] == "12"


def test_list_categories_and_locations() -> None:
    cat = catalog.create_category("Caps")
    catalog.add_attribute(cat, "volts", "Volts", "integer", required=True)
    shelf = make_location("Shelf")
    bin_ = make_location("Bin", shelf)

    categories = call("list_categories")["categories"]
    attrs = next(c for c in categories if c["name"] == "Caps")["attributes"]
    assert attrs == [
        {
            "id": AttributeDefinition.objects.get().pk,
            "key": "volts",
            "label": "Volts",
            "type": "integer",
            "choices": [],
            "required": True,
        }
    ]
    names = {x["id"]: x["full_name"] for x in call("list_locations")["locations"]}
    assert names == {shelf.pk: "Shelf", bin_.pk: "Shelf / Bin"}
    below = call("list_locations", parent_id=shelf.pk)["locations"]
    assert [x["id"] for x in below] == [bin_.pk]


def test_projects_availability_and_shopping_list() -> None:
    part = stocked(3, name="Servo", price_micros=2_500_000)
    project = planned((part, 10), name="Arm")

    listed = call("list_projects", status="planned")["projects"]
    assert [(p["id"], p["short_lines"]) for p in listed] == [(project.pk, 1)]

    detail = call("get_project", project_id=project.pk)
    line = detail["lines"][0]
    assert line["shortfall"]["amount"] == "7"
    assert line["quantity"]["amount"] == "10"

    check = call("check_project_availability", project_id=project.pk)
    assert check["can_complete"] is False
    assert check["to_buy"][0]["to_buy"]["amount"] == "7"
    assert check["to_buy"][0]["estimated_cost"] == "17.50"

    shopping = call("shopping_list")
    assert [i["part_id"] for i in shopping["items"]] == [part.pk]
    assert shopping["estimated_cost"] == "17.50"
    assert shopping["items"][0]["containers"] is None


def test_recent_changes_filters_by_source_and_drops_photo_storage_names() -> None:
    part = make_part()
    photo = make_photo(part)
    with use_actor(SYSTEM_ACTOR):
        stock.receive(part, make_location(), 1)
    call(
        "adjust_stock",
        part_id=part.pk,
        delta="1",
        location_id=StockItem.objects.get().location_id,
    )
    event = AuditEvent.objects.create(source="web", action="photo.add", username="u")
    AuditChange.objects.create(
        event=event,
        seq=0,
        model="inventory.PartPhoto",
        object_id=str(photo.pk),
        op="create",
        after={
            "id": photo.pk,
            "file": photo.file.name,
            "thumb": photo.thumb.name,
            "sha256": photo.sha256,
            "width": 1,
        },
    )

    mcp_events = call("recent_changes", source="mcp")["events"]
    assert [e["action"] for e in mcp_events] == ["stock.adjust"]
    web = call("recent_changes", source="web")["events"][0]
    assert web["changes"][0]["after"] == {"id": photo.pk, "width": 1}
    assert photo.file.name not in json.dumps(call("recent_changes"))
    assert "source" in tool_error("recent_changes", source="elsewhere")


# --- write tools -------------------------------------------------------------------


def test_add_part_with_initial_quantity_is_one_attributed_event(user, token) -> None:
    cat = catalog.create_category("Fasteners")
    catalog.add_attribute(cat, "length", "Length (mm)", "integer")
    place = make_location("Bin A")
    before = AuditEvent.objects.count()

    result = call(
        "add_part",
        category="fasteners",
        name="M4 bolt",
        unit="count",
        attributes={"length": 12},
        min_stock="5",
        initial_quantity="40",
        location_id=place.pk,
    )

    assert result["on_hand"] == {"amount": "40", "unit": "count"}
    assert result["min_stock"]["amount"] == "5"
    assert AuditEvent.objects.count() == before + 1
    event = last_event()
    assert (event.source, event.user_id, event.token_id) == (
        "mcp",
        user.pk,
        token[0].pk,
    )
    assert event.token_name == "claude"  # noqa: S105
    assert {c.model for c in event.changes.all()} == {
        "inventory.PartType",
        "inventory.StockItem",
    }
    assert PartType.objects.get(pk=result["id"]).attributes == {"length": 12}
    assert (event.action, event.summary) == (
        "part.create",
        "Added part M4 bolt with 40 pcs",
    )
    verify_clean()


def test_add_part_without_stock_and_with_fractional_unit() -> None:
    make_category("Filament")
    result = call(
        "add_part", category="Filament", name="PLA", unit="g", min_stock="250.5"
    )
    assert result["on_hand"]["amount"] == "0"
    assert PartType.objects.get(pk=result["id"]).min_stock == 250_500
    assert result["stock"] == []


@pytest.mark.parametrize(
    "arguments, expected",
    [
        ({"category": "Nope"}, "No category named"),
        ({"initial_quantity": "5"}, "must be given together"),
        ({"attributes": {"bogus": 1}}, "unknown attribute"),
        ({"unit": "parsec"}, "unit"),
        ({"min_stock": 1.5}, "min_stock"),
        ({"min_stock": "0.0001"}, "decimal places"),
        ({"name": ""}, "name"),
        ({"name": "x" * 201}, "name"),
    ],
)
def test_add_part_rejects_bad_input_and_writes_nothing(arguments, expected) -> None:
    make_category("Misc")
    base = {"category": "Misc", "name": "Thing", "unit": "count"}
    before = snapshot()
    assert expected in tool_error("add_part", **{**base, **arguments})
    assert snapshot() == before


def test_add_part_rolls_back_the_part_when_receiving_fails() -> None:
    make_category("Misc")
    before = snapshot()
    message = tool_error(
        "add_part",
        category="Misc",
        name="Huge",
        unit="count",
        initial_quantity="999999999999999999",
        location_id=make_location().pk,
    )
    assert "maximum" in message
    assert snapshot() == before


def test_adjust_stock_receive_remove_and_recount() -> None:
    part = make_part()
    place = make_location("Shelf")

    call("adjust_stock", part_id=part.pk, delta="10", location_id=place.pk)
    assert counters(part) == (10, 0)
    call("adjust_stock", part_id=part.pk, delta="-4", reason="used on bench")
    assert counters(part) == (6, 0)
    assert "used on bench" in last_event().summary
    call("adjust_stock", part_id=part.pk, set_to="25", location_id=place.pk)
    assert counters(part) == (25, 0)
    assert last_event().action == "stock.adjust"
    verify_clean()


def test_adjust_stock_receive_summary_keeps_the_reason() -> None:
    part = make_part(name="Washer")
    call(
        "adjust_stock",
        part_id=part.pk,
        delta="3",
        location_id=make_location().pk,
        reason="delivery",
    )
    assert last_event().summary == "Received 3 pcs of Washer: delivery"


@pytest.mark.parametrize("bad", [" ", "\n", "a\x00b", "two\nlines", "tab\there"])
def test_names_must_be_clean_in_add_part_and_create_project(bad) -> None:
    make_category("Misc")
    before = snapshot(), Project.objects.count()
    assert "name" in tool_error("add_part", category="Misc", name=bad, unit="count")
    assert "name" in tool_error("create_project", name=bad, lines=[])
    assert (snapshot(), Project.objects.count()) == before


def test_names_are_stripped() -> None:
    make_category("Misc")
    assert (
        call("add_part", category="Misc", name="  Padded  ", unit="count")["name"]
        == "Padded"
    )
    assert call("create_project", name="  Plan  ", lines=[])["name"] == "Plan"


@pytest.mark.parametrize(
    "text",
    [
        "1e3",
        "1E3",
        "1_000",
        "５",
        "٣",
        "5.",
        ".5",
        "",
        "  ",
        "1,5",
        "0x10",
        "1 2",
        "--1",
        "NaN",
        "Infinity",
    ],
)
def test_quantity_text_must_be_plain_ascii_decimal(text) -> None:
    part = make_part()
    place = make_location()
    before = snapshot()
    message = tool_error(
        "adjust_stock", part_id=part.pk, delta=text, location_id=place.pk
    )
    assert "plain decimal" in message
    assert tool_error(
        "adjust_stock", part_id=part.pk, set_to=text, location_id=place.pk
    )
    assert snapshot() == before and counters(part) == (0, 0)


def test_plain_quantity_text_is_accepted_with_surrounding_space() -> None:
    part = make_part(unit="g")
    call(
        "adjust_stock", part_id=part.pk, delta=" 1.50 ", location_id=make_location().pk
    )
    assert counters(part) == (1500, 0)


def test_adjust_stock_decimal_quantities_are_exact() -> None:
    part = make_part(unit="g")
    place = make_location()
    call("adjust_stock", part_id=part.pk, delta="0.001", location_id=place.pk)
    call("adjust_stock", part_id=part.pk, delta="0.002", location_id=place.pk)
    assert counters(part) == (3, 0)  # milligrams
    result = call("adjust_stock", part_id=part.pk, delta="-0.003")
    assert result["on_hand"]["amount"] == "0"
    assert "decimal places" in tool_error(
        "adjust_stock", part_id=part.pk, delta="0.0005", location_id=place.pk
    )


def test_adjust_stock_tracked_part_uses_instances() -> None:
    part = make_part(tracked_individually=True)
    place = make_location()
    call("adjust_stock", part_id=part.pk, delta="500", location_id=place.pk)
    call("adjust_stock", part_id=part.pk, delta="300", location_id=place.pk)
    rows = list(StockItem.objects.filter(part_type=part))
    assert sorted(r.quantity for r in rows) == [300, 500]
    assert "stock_item_id" in tool_error("adjust_stock", part_id=part.pk, delta="1")
    spool = rows[0]
    call("adjust_stock", part_id=part.pk, set_to="0", stock_item_id=spool.pk)
    spool.refresh_from_db()
    assert spool.quantity == 0


def test_adjust_stock_containers_receives_that_many_as_one_event() -> None:
    part = make_part(tracked_individually=True, unit="ml", container_size=500_000_000)
    events = AuditEvent.objects.count()

    result = call(
        "adjust_stock", part_id=part.pk, containers=2, location_id=make_location().pk
    )

    assert [row["quantity"]["amount"] for row in result["stock"]] == ["500", "500"]
    assert AuditEvent.objects.count() == events + 1


def test_adjust_stock_refuses_ambiguous_or_missing_targets() -> None:
    part = make_part()
    first, second = make_location(), make_location()
    stock.receive(part, first, 5)
    other = stock.receive(make_part(), second, 5)
    stock.receive(part, second, 5)
    empty = make_part()
    before = snapshot()

    assert "several places" in tool_error("adjust_stock", part_id=part.pk, delta="1")
    assert "does not belong" in tool_error(
        "adjust_stock", part_id=part.pk, delta="1", stock_item_id=other.pk
    )
    assert "exactly one" in tool_error("adjust_stock", part_id=part.pk)
    assert "exactly one" in tool_error(
        "adjust_stock", part_id=part.pk, delta="1", set_to="2"
    )
    assert "location_id" in tool_error("adjust_stock", part_id=empty.pk, delta="1")
    assert "no matching stock row" in tool_error(
        "adjust_stock", part_id=empty.pk, delta="-1", location_id=first.pk
    )
    assert "not in location" in tool_error(
        "adjust_stock",
        part_id=part.pk,
        delta="1",
        location_id=second.pk,
        stock_item_id=StockItem.objects.get(part_type=part, location=first).pk,
    )
    assert snapshot() == before
    assert counters(part) == (10, 0)


def test_adjust_stock_below_zero_is_refused_with_no_change() -> None:
    part = stocked(3)
    events = AuditEvent.objects.count()
    assert "not enough stock" in tool_error("adjust_stock", part_id=part.pk, delta="-4")
    assert counters(part) == (3, 0)
    assert AuditEvent.objects.count() == events


def test_adjust_stock_that_breaks_a_reservation_names_the_holding_project() -> None:
    part = stocked(10)
    planned((part, 8), name="Drone")
    reservations.reserve(Project.objects.get(name="Drone"))
    events = AuditEvent.objects.count()

    message = tool_error("adjust_stock", part_id=part.pk, delta="-5")

    assert "Drone" in message
    assert counters(part) == (10, 8)
    assert AuditEvent.objects.count() == events


def test_create_project_builds_bom_without_moving_stock() -> None:
    cat = make_category()
    a = stocked(10, category=cat)
    b = make_part(cat, unit="g")
    events = AuditEvent.objects.count()

    result = call(
        "create_project",
        name="Robot",
        lines=[
            {"part_id": a.pk, "quantity": "4"},
            {"part_id": b.pk, "quantity": "2.5"},
        ],
        status="active",
    )

    assert result["status"] == "active"
    assert [(ln["part_id"], ln["quantity"]["amount"]) for ln in result["lines"]] == [
        (a.pk, "4"),
        (b.pk, "2.5"),
    ]
    assert (
        ProjectLine.objects.get(project_id=result["id"], part_type=b).quantity == 2500
    )
    assert counters(a) == (10, 0)
    assert AuditEvent.objects.count() == events + 1
    assert last_event().action == "project.create"


def test_create_project_rejects_bad_lines_and_writes_nothing() -> None:
    part = make_part()
    cases = [
        ([{"part_id": 999999, "quantity": "1"}], "No part with id"),
        ([{"part_id": part.pk, "quantity": 1.5}], "quantity"),
        ([{"part_id": part.pk, "quantity": "0"}], "between 1 and"),
        ([{"part_id": part.pk, "quantity": "1", "extra": 1}], "extra"),
        ([{"part_id": str(part.pk), "quantity": "1"}], "part_id"),
        ("not a list", "lines"),
    ]
    for lines, expected in cases:
        assert expected in tool_error("create_project", name="P", lines=lines)
    assert Project.objects.count() == 0


def test_create_project_refuses_duplicate_parts_and_bad_status() -> None:
    part = make_part()
    dup = [{"part_id": part.pk, "quantity": "1"}] * 2
    assert "only once" in tool_error("create_project", name="P", lines=dup)
    assert "status" in tool_error("create_project", name="P", lines=[], status="done")
    assert Project.objects.count() == 0


def test_reserve_and_release_are_one_event_each_and_move_only_holds() -> None:
    cat = make_category()
    a = stocked(5, category=cat)
    b = stocked(2, category=cat)
    project = planned((a, 4), (b, 4), name="Rig")

    events = AuditEvent.objects.count()
    result = call("reserve_for_project", project_id=project.pk)
    assert AuditEvent.objects.count() == events + 1
    assert {c["part_id"]: c["amount"]["amount"] for c in result["changed"]} == {
        a.pk: "4",
        b.pk: "2",
    }
    assert counters(a) == (5, 4) and counters(b) == (2, 2)

    call("release_reservations", project_id=project.pk, part_ids=[a.pk])
    assert counters(a) == (5, 0) and counters(b) == (2, 2)
    call("release_reservations", project_id=project.pk)
    assert counters(b) == (2, 0)
    call("reserve_for_project", project_id=project.pk, part_ids=[b.pk, b.pk])
    assert counters(b) == (2, 2)
    assert last_event().action == "project.reserve"
    verify_clean()


def test_reserve_part_ids_in_several_parts_is_a_single_event() -> None:
    cat = make_category()
    a, b = stocked(5, category=cat), stocked(5, category=cat)
    project = planned((a, 1), (b, 1))
    events = AuditEvent.objects.count()
    call("reserve_for_project", project_id=project.pk, part_ids=[a.pk, b.pk])
    assert AuditEvent.objects.count() == events + 1
    assert counters(a) == (5, 1) and counters(b) == (5, 1)


def test_reserve_rejects_parts_not_on_the_bom_and_closed_projects() -> None:
    on_bom, off_bom = stocked(5), stocked(5)
    project = planned((on_bom, 1))
    assert "no line for part id" in tool_error(
        "reserve_for_project", project_id=project.pk, part_ids=[off_bom.pk]
    )
    call("set_project_status", project_id=project.pk, status="cancelled")
    before = AuditEvent.objects.count()
    assert "no longer be edited" in tool_error(
        "reserve_for_project", project_id=project.pk
    )
    assert AuditEvent.objects.count() == before


def test_set_project_status_done_consumes_stock() -> None:
    part = stocked(10)
    project = planned((part, 6))
    call("reserve_for_project", project_id=project.pk)

    result = call("set_project_status", project_id=project.pk, status="done")

    assert result["status"] == "done"
    assert counters(part) == (4, 0)
    assert last_event().action == "project.complete"
    assert "cannot become" in tool_error(
        "set_project_status", project_id=project.pk, status="active"
    )
    verify_clean()


def test_set_project_status_done_with_shortfall_lists_it_and_changes_nothing() -> None:
    short = stocked(2, name="Gearbox")
    fine = stocked(9, name="Bolt")
    project = planned((fine, 3), (short, 5), name="Mill")
    events = AuditEvent.objects.count()

    message = tool_error("set_project_status", project_id=project.pk, status="done")

    assert "Gearbox" in message and f"part_id {short.pk}" in message
    assert "Bolt" not in message
    assert counters(short) == (2, 0) and counters(fine) == (9, 0)
    assert Project.objects.get(pk=project.pk).status == "planned"
    assert AuditEvent.objects.count() == events

    partial = call(
        "set_project_status", project_id=project.pk, status="done", allow_partial=True
    )
    assert partial["status"] == "done"
    assert counters(short) == (0, 0) and counters(fine) == (6, 0)


def test_set_project_status_cancel_releases_holds() -> None:
    part = stocked(5)
    project = planned((part, 5))
    call("reserve_for_project", project_id=project.pk)
    call("set_project_status", project_id=project.pk, status="cancelled")
    assert counters(part) == (5, 0)
    verify_clean()


# --- guard, attribution, errors ------------------------------------------------------


def db_state() -> tuple:
    """Everything a write tool could change."""
    return (
        AuditEvent.objects.count(),
        list(Checkout.objects.values_list("id", "quantity", "returned_at")),
        list(StockItem.objects.values_list("id", "condition")),
        list(PartType.objects.values_list("id", "on_hand", "reserved")),
        list(StockItem.objects.values_list("id", "quantity")),
        list(Project.objects.values_list("id", "status")),
        list(ProjectLine.objects.values_list("id", "quantity", "reserved")),
        list(PartType.objects.values_list("name", "notes")),
        list(Project.objects.values_list("name", "description")),
        list(ShoppingTick.objects.values_list("part_id", "amount")),
        list(Category.objects.values_list("id", "name")),
        list(AttributeDefinition.objects.values_list("id", "label")),
        list(Location.objects.values_list("id", "name", "path")),
        list(MaintenanceTask.objects.values_list("id", "name")),
    )


def write_tool_names() -> set[str]:
    return {
        t.name
        for t in tool_infos()
        if t.annotations and not t.annotations.read_only_hint
    }


def write_calls() -> dict[str, dict]:
    """One valid call per write tool. Every write tool must have an entry."""
    part = stocked(5, category=Category.objects.get_or_create(name="Cat")[0])
    wanted = make_part(name="Wanted", min_stock=1)
    open_ = planned((part, 2), name="Open")
    held = planned((part, 2), name="Held")
    reservations.reserve(held)
    place = make_location()
    wrench = make_part(name="Printer", is_tool=True, tracked_individually=True)
    item = stock.receive(wrench, place, 1)
    job = MaintenanceTask.objects.create(stock_item=item, name="Lubricate")
    saw = make_part(name="Saw", is_tool=True)
    lent = tools.take_out(stock.receive(saw, place, 1), holder="Alex")
    first, second = make_photo(part), make_photo(part)
    new_parts = "category,name,unit\nCat,Imported,count\n"
    return {
        "add_photo_from_url": {"part_id": part.pk, "url": PHOTO_URL},
        "photo_upload_link": {"part_id": part.pk},
        "update_photo": {
            "photo_id": second.pk,
            "caption": "Front",
            "make_primary": True,
        },
        "reorder_photos": {"part_id": part.pk, "photo_ids": [second.pk, first.pk]},
        "import_csv": {
            "kind": "parts",
            "csv_text": new_parts,
            "expected_sha256": hashlib.sha256(new_parts.encode()).hexdigest(),
        },
        "complete_job": {"job_id": job.pk},
        "save_job": {"name": "Tighten", "supplies": [], "part_id": wrench.pk},
        "take_out": {"part_id": wrench.pk, "holder": "Sam"},
        "return_tool": {"checkout_id": lent.pk},
        "write_off": {"reason": "lost", "stock_item_id": item.pk},
        "set_condition": {"condition": "broken", "stock_item_id": item.pk},
        "set_kit": {"items": [{"name": "Hex key"}], "stock_item_id": item.pk},
        "update_part": {"part_id": part.pk, "notes": "Blue ones"},
        "save_category": {"name": "Other"},
        "save_attribute": {
            "category_id": part.category_id,
            "key": "volts",
            "label": "Volts",
            "type": "integer",
        },
        "save_location": {"name": "New shelf"},
        "move_stock": {
            "stock_item_id": part.stock_items.get().pk,
            "location_id": make_location().pk,
        },
        "delete": {"kind": "job", "id": job.pk},
        "add_part": {"category": "Cat", "name": "New", "unit": "count"},
        "adjust_stock": {"part_id": part.pk, "delta": "1", "location_id": place.pk},
        "create_project": {"name": "New", "lines": []},
        "update_project": {"project_id": open_.pk, "name": "Renamed"},
        "set_project_lines": {"project_id": open_.pk, "remove_part_ids": [part.pk]},
        # Reserved by "Held", so more is needed and it is on the shopping list.
        "set_shopping_tick": {"part_id": wanted.pk, "ticked": True},
        "reserve_for_project": {"project_id": open_.pk},
        "release_reservations": {"project_id": held.pk},
        "set_project_status": {"project_id": open_.pk, "status": "cancelled"},
    }


def test_every_write_tool_has_a_guard_case() -> None:
    assert set(write_calls()) == write_tool_names()
    assert write_tool_names() == {
        "add_photo_from_url",
        "add_part",
        "adjust_stock",
        "create_project",
        "reserve_for_project",
        "release_reservations",
        "set_project_status",
        "save_job",
        "complete_job",
        "take_out",
        "return_tool",
        "write_off",
        "set_condition",
        "set_kit",
        "update_part",
        "save_category",
        "save_attribute",
        "save_location",
        "move_stock",
        "delete",
        "photo_upload_link",
        "update_photo",
        "reorder_photos",
        "update_project",
        "set_project_lines",
        "set_shopping_tick",
        "import_csv",
    }


@pytest.mark.parametrize("name", sorted(write_tool_names()))
def test_write_tools_refuse_a_read_only_token(name, readonly_token) -> None:
    arguments = write_calls()[name]
    before = db_state()
    with use_actor(verify(readonly_token[1])):
        assert "read-only" in tool_error(name, **arguments)
    assert db_state() == before


@pytest.mark.parametrize("name", sorted(write_tool_names()))
def test_write_tools_refuse_when_no_mcp_actor_is_bound(name) -> None:
    arguments = write_calls()[name]
    events = AuditEvent.objects.count()
    with use_actor(SYSTEM_ACTOR):
        assert "No authenticated MCP actor" in tool_error(name, **arguments)
    assert AuditEvent.objects.count() == events


def test_read_tools_work_for_a_read_only_token(readonly_token) -> None:
    part = stocked(3)
    with use_actor(verify(readonly_token[1])):
        assert call("get_part", part_id=part.pk)["id"] == part.pk
        assert call("low_stock")["parts"] == []


# Ticks are shared marks, not activity; photo_upload_link writes nothing, and the upload it
# allows is audited (see below).
UNAUDITED = {"set_shopping_tick", "photo_upload_link"}


@pytest.mark.parametrize("name", sorted(write_tool_names() - UNAUDITED))
def test_every_write_tool_records_token_and_user(name, user, token, web) -> None:
    arguments = write_calls()[name]
    before = AuditEvent.objects.count()

    call(name, **arguments)

    assert AuditEvent.objects.count() == before + 1
    event = last_event()
    assert (event.source, event.user_id, event.username) == (
        "mcp",
        user.pk,
        user.username,
    )
    assert (event.token_id, event.token_name) == (token[0].pk, "claude")
    verify_clean()


def upload(ticket: str):
    """Post a photo as an MCP client does: no session, CSRF enforced."""
    image = SimpleUploadedFile("x.png", image_bytes("PNG"), content_type="image/png")
    with use_actor(SYSTEM_ACTOR):  # the request binds its own actor, not this test's
        return Client(enforce_csrf_checks=True).post(
            "/photos/upload/", {"image": image}, headers={"X-Upload-Ticket": ticket}
        )


def test_an_upload_link_adds_a_photo_audited_to_its_token(
    settings, user, token
) -> None:
    settings.HOARDWARE_BASE_URL = "https://hoardware.test/"
    part = make_part()
    link = call("photo_upload_link", part_id=part.pk)
    assert link["url"] == "https://hoardware.test/photos/upload/"

    response = upload(link["headers"]["X-Upload-Ticket"])

    assert response.status_code == 201
    assert PartPhoto.objects.get(part_type=part).pk == response.json()["id"]
    event = last_event()
    assert (event.action, event.source, event.user_id, event.token_id) == (
        "photo.add",
        "mcp",
        user.pk,
        token[0].pk,
    )


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("expired", 401),
        ("tampered", 401),
        ("revoked", 401),
        ("token_expired", 401),
        ("inactive_user", 401),
        ("read_only", 403),
    ],
)
def test_upload_refuses_a_bad_ticket_or_token(
    case, status, monkeypatch, user, token
) -> None:
    part = make_part()
    row = token[0]
    with monkeypatch.context() as m:
        if case == "expired":
            past = time.time() - photo_service.UPLOAD_TICKET_MAX_AGE - 5
            m.setattr("django.core.signing.time.time", lambda: past)
        ticket = photo_service.upload_ticket(part.pk, row.pk)
    match case:
        case "tampered":  # another part id under the old signature
            other = photo_service.upload_ticket(make_part().pk, row.pk)
            ticket = other.split(":", 1)[0] + ":" + ticket.split(":", 1)[1]
        case "revoked":
            revoke(row)
        case "token_expired":
            ApiToken.objects.filter(pk=row.pk).update(expires_at=timezone.now())
        case "inactive_user":
            get_user_model().objects.filter(pk=user.pk).update(is_active=False)
        case "read_only":
            ApiToken.objects.filter(pk=row.pk).update(read_only=True)

    response = upload(ticket)

    assert response.status_code == status
    assert "error" in response.json()
    assert not PartPhoto.objects.exists()


def test_a_caption_and_primary_change_can_be_undone() -> None:
    part = make_part()
    first, second = (
        photo_service.add_photo(part, io.BytesIO(image_bytes(color=color)))
        for color in ((1, 2, 3), (4, 5, 6))
    )
    call("update_photo", photo_id=second.pk, caption="Front", make_primary=True)

    undo(last_event())

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.is_primary, second.is_primary, second.caption) == (True, False, "")


def test_import_csv_without_a_hash_previews_and_writes_nothing() -> None:
    text = "category,name,unit\nBolts,M3,count\nBolts,M4,nonsense\n"
    before = db_state(), AuditEvent.objects.count()

    result = call("import_csv", kind="parts", csv_text=text)

    assert result["applied"] is False
    assert result["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert (result["counts"]["create"], result["counts"]["error"]) == (1, 1)
    assert [r["line"] for r in result["rows"]] == [2]
    assert [r["line"] for r in result["errors"]] == [3]
    assert (db_state(), AuditEvent.objects.count()) == before


def test_an_import_csv_preview_does_not_hold_the_write_lock(monkeypatch) -> None:
    locked, plan = [], csvio.plan_import

    def recording(data, kind):
        locked.append(connection.in_atomic_block)
        return plan(data, kind)

    monkeypatch.setattr(csvio, "plan_import", recording)

    call("import_csv", kind="parts", csv_text="category,name,unit\nBolts,M3,count\n")

    assert locked == [False]


def test_import_csv_applies_only_the_previewed_text() -> None:
    text = "category,name,unit\nBolts,M3,count\n"
    sha256 = call("import_csv", kind="parts", csv_text=text)["sha256"]
    changed = text + "Bolts,M4,count\n"

    message = tool_error(
        "import_csv", kind="parts", csv_text=changed, expected_sha256=sha256
    )

    assert "changed after the preview" in message
    assert not PartType.objects.exists() and not AuditEvent.objects.exists()

    result = call("import_csv", kind="parts", csv_text=text, expected_sha256=sha256)

    assert result["applied"] is True
    assert list(PartType.objects.values_list("name", flat=True)) == ["M3"]
    assert last_event().action == "import"


def repeatable_call(name: str) -> tuple[str, dict]:
    """A call that changes stock or logs work each time it is applied."""
    category = make_category("Cat")
    bulk = make_part(category, "Bulk")
    place = make_location("Shelf")
    lot = stock.receive(bulk, place, 9)
    saw = make_part(category, "Saw", is_tool=True)
    saws = stock.receive(saw, place, 9)
    match name:
        case "adjust":
            return "adjust_stock", {"part_id": bulk.pk, "delta": "1"}
        case "receive":
            bin_ = make_location("Bin")
            return "adjust_stock", {
                "part_id": make_part(category).pk,
                "delta": "2",
                "location_id": bin_.pk,
            }
        case "containers":
            bottle = make_part(
                category,
                unit="ml",
                tracked_individually=True,
                container="bottle",
                container_size=500,
            )
            return "adjust_stock", {
                "part_id": bottle.pk,
                "containers": 2,
                "location_id": place.pk,
            }
        case "move":
            return "move_stock", {
                "stock_item_id": lot.pk,
                "location_id": make_location("Box").pk,
                "quantity": "2",
            }
        case "job":  # more than there is, so the run is also cut short
            printer = make_part(name="Printer", is_tool=True, tracked_individually=True)
            job = tools.save_job(
                stock.receive(printer, place, 1), name="Oil", supplies=[(bulk, 20)]
            )
            return "complete_job", {"job_id": job.pk}
        case "write_off":
            return "write_off", {"reason": "lost", "stock_item_id": saws.pk}
        case "take_out":
            StockItem.objects.filter(pk=saws.pk).update(condition="broken")
            return "take_out", {"stock_item_id": saws.pk, "holder": "Sam"}
        case "return":
            lent = tools.take_out(saws, 3, holder="Alex")
            return "return_tool", {"checkout_id": lent.pk, "quantity": "1"}
        case _:  # a tracked part, so that each import adds another row
            make_part(category, "Drill", is_tool=True, tracked_individually=True)
            text = "category,part,location_path,quantity\nCat,Drill,Shelf,1\n"
            return "import_csv", {
                "kind": "stock",
                "csv_text": text,
                "expected_sha256": hashlib.sha256(text.encode()).hexdigest(),
            }


REPEATABLE = [
    "adjust",
    "receive",
    "containers",
    "move",
    "job",
    "write_off",
    "take_out",
    "return",
    "import",
]


@pytest.mark.parametrize("case", REPEATABLE)
def test_a_repeat_with_the_same_request_id_applies_once(case) -> None:
    name, arguments = repeatable_call(case)

    def state() -> tuple:
        return db_state(), MaintenanceLog.objects.count()

    first = call(name, **arguments, request_id="one")
    applied = state()
    again = call(name, **arguments, request_id="one")

    assert state() == applied
    assert (again["already_applied"], again["undone"]) == (True, False)
    assert again["applied_at"] == last_event().at.isoformat()
    assert "already_applied" not in first
    for key in ("stock_item_id", "used", "warning"):
        assert again.get(key) == first.get(key)
    if case == "take_out":
        assert again["warning"]
    if case == "move":  # once undone and redone, the replay must not name a row
        undo(last_event())
        undo(last_event())
        assert "stock_item_id" not in call(name, **arguments, request_id="one")


def test_every_tool_that_takes_a_request_id_is_covered() -> None:
    taking = {
        t.name for t in tool_infos() if "request_id" in t.input_schema["properties"]
    }

    assert taking == {
        "adjust_stock",
        "move_stock",
        "complete_job",
        "write_off",
        "take_out",
        "return_tool",
        "import_csv",
    }


def test_a_request_id_is_refused_for_another_call_and_kept_after_an_undo() -> None:
    name, arguments = repeatable_call("take_out")
    call(name, **arguments, request_id="one")
    before = db_state()

    message = tool_error(name, **arguments | {"holder": "Kim"}, request_id="one")

    assert "already used" in message and db_state() == before
    undo(last_event())
    undone = db_state()
    again = call(name, **arguments, request_id="one")
    assert (again["already_applied"], again["undone"]) == (True, True)
    assert db_state() == undone


def test_there_is_no_undo_and_no_tool_takes_file_data() -> None:
    names = {t.name for t in tool_infos()}
    assert not [n for n in names if "undo" in n]
    assert {n for n in names if "upload" in n or "photo" in n} == {
        "add_photo_from_url",
        "get_photo",
        "photo_upload_link",
        "update_photo",
        "reorder_photos",
    }
    for info in tool_infos():
        arguments = set(info.input_schema.get("properties", {}))
        assert not arguments & {"file", "data", "bytes", "image", "upload"}


def test_unexpected_errors_are_logged_and_never_leak(monkeypatch, caplog) -> None:
    part = stocked(5)

    def boom(*args, **kwargs):
        raise RuntimeError("SELECT secret FROM /srv/hoardware/db.sqlite3 Traceback")

    monkeypatch.setattr(stock, "adjust", boom)
    with caplog.at_level(logging.ERROR, logger="mcp_endpoint.tools"):
        message = tool_error("adjust_stock", part_id=part.pk, delta="1")

    assert message.endswith("Internal error; the details are in the server log.")
    assert "secret" in caplog.text  # the operator still gets the cause
    assert counters(part) == (5, 0)


def test_unexpected_errors_in_read_tools_do_not_leak_either(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise OSError("/etc/passwd unreadable")

    monkeypatch.setattr("mcp_endpoint.tools.read.availability.check", boom)
    project = planned((stocked(1), 1))
    message = tool_error("get_project", project_id=project.pk)
    assert "passwd" not in message and "Internal error" in message


def test_database_busy_is_a_retryable_tool_error(monkeypatch) -> None:
    part = stocked(5)

    def locked(*args, **kwargs):
        raise OperationalError("database is locked")

    monkeypatch.setattr(stock, "adjust", locked)
    message = tool_error("adjust_stock", part_id=part.pk, delta="1")
    assert "busy" in message and "locked" not in message


def test_service_validation_errors_become_readable_messages() -> None:
    cat = make_category("Misc")
    make_part(cat, "Dup")
    before = snapshot()
    message = tool_error("add_part", category="Misc", name="dup", unit="count")
    assert "Traceback" not in message and "Internal error" not in message
    assert snapshot() == before


def test_registry_imports_first_in_a_fresh_process() -> None:
    """Tools register from AppConfig.ready(), so no import order creates a cycle."""
    code = (
        "import django; django.setup(); import mcp_endpoint.registry; "
        "from mcp_endpoint.server import server; import asyncio; "
        "print(len(asyncio.run(server.list_tools())))"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "41"


def test_update_part_changes_only_what_is_sent() -> None:
    cat = catalog.create_category("Caps")
    catalog.add_attribute(cat, "volts", "Volts", "integer")
    catalog.add_attribute(cat, "case", "Case", "text")
    part = catalog.create_part_type(
        cat, "100n", "count", {"volts": 50, "case": "0805"}, notes="keep", min_stock=10
    )

    call("update_part", part_id=part.pk, name="100 nF", attributes={"case": None})
    part.refresh_from_db()
    assert (part.name, part.notes, part.min_stock) == ("100 nF", "keep", 10)
    assert part.attributes == {"volts": 50}

    call(
        "update_part",
        part_id=part.pk,
        min_stock="",
        price_per_unit="0.05",
        supplier_url="example.com/x",
    )
    part.refresh_from_db()
    assert (part.name, part.min_stock, part.price_micros) == ("100 nF", None, 50_000)
    assert part.supplier_url == "https://example.com/x"
    long = "y" * 201
    catalog.add_attribute(cat, "film", "Film", "choice", [long])
    call("update_part", part_id=part.pk, attributes={"film": long})

    # The part form's limit, which the service does not set.
    refused = tool_error("update_part", part_id=part.pk, attributes={"case": "x" * 201})
    assert "at most 200" in refused
    assert "notes" in tool_error("update_part", part_id=part.pk, notes="x" * 10_001)


def test_a_converting_unit_change_needs_the_token_from_its_preview() -> None:
    part = make_part(unit="m", min_stock=2000)  # 2 m
    lot = stock.receive(part, make_location(), 3000)
    before = db_state()

    preview = call("update_part", part_id=part.pk, unit="cm")
    assert preview["changed"] is False
    assert {"what": "Minimum stock", "now": "2 m", "after": "200 cm"} in preview[
        "converted"
    ]
    wrong = call("update_part", part_id=part.pk, unit="cm", confirm_unit_change="no")
    assert wrong["changed"] is False
    assert db_state() == before

    token_ = preview["confirm_unit_change"]
    call("update_part", part_id=part.pk, unit="cm", confirm_unit_change=token_)
    part.refresh_from_db()
    lot.refresh_from_db()
    assert (part.unit, part.min_stock, lot.quantity) == ("cm", 200_000_000, 300_000_000)
    verify_clean()


def test_a_confirm_token_fits_only_the_part_and_amounts_it_showed() -> None:
    part, twin = (make_part(name=n, unit="m", min_stock=2000) for n in "AB")
    ask = {"unit": "cm", "min_stock": "300"}
    token_ = call("update_part", part_id=part.pk, **ask)["confirm_unit_change"]

    other = call("update_part", part_id=twin.pk, **ask, confirm_unit_change=token_)
    assert other["changed"] is False
    call("update_part", part_id=part.pk, min_stock="9")  # edited since the preview
    stale = call("update_part", part_id=part.pk, **ask, confirm_unit_change=token_)
    assert stale["changed"] is False


def test_a_confirmed_unit_change_cannot_be_replayed() -> None:
    part = make_part(unit="m", min_stock=2000)
    ask = {"part_id": part.pk, "unit": "cm", "min_stock": "300"}
    ask["confirm_unit_change"] = call("update_part", **ask)["confirm_unit_change"]
    call("update_part", **ask)
    call("update_part", part_id=part.pk, min_stock="500")
    before = db_state()

    assert "No unit change" in tool_error("update_part", **ask)
    part.refresh_from_db()
    assert db_state() == before and part.min_stock == 500_000_000


def test_a_unit_change_of_kind_keeps_the_number_as_it_reads() -> None:
    part = make_part(min_stock=5)

    call("update_part", part_id=part.pk, unit="g")

    part.refresh_from_db()
    assert (part.unit, part.min_stock) == ("g", 5000)


def test_delete_refuses_a_row_in_use() -> None:
    part = stocked(1)
    place = part.stock_items.get().location
    before = db_state()

    for kind, pk in (
        ("part", part.pk),
        ("category", part.category_id),
        ("location", place.pk),
    ):
        tool_error("delete", kind=kind, id=pk)
    assert db_state() == before

    unused = make_part()
    call("delete", kind="part", id=unused.pk)
    assert not PartType.objects.filter(pk=unused.pk).exists()


def test_offset_reads_past_the_first_page() -> None:
    ids = [make_part(name=f"Part {n}").pk for n in range(5)]
    places = [make_location(f"Bin {n}").pk for n in range(3)]

    second = call("search_parts", limit=2, offset=2)
    last = call("search_parts", limit=2, offset=4)

    assert [p["id"] for p in second["parts"]] == ids[2:4] and second["truncated"]
    assert [p["id"] for p in last["parts"]] == ids[4:] and not last["truncated"]
    rest = call("list_locations", offset=2)["locations"]
    assert [x["id"] for x in rest] == places[2:]


def test_save_location_renames_and_moves_as_one_event() -> None:
    shelf = make_location("Shelf")
    box = make_location("Box")
    events = AuditEvent.objects.count()

    result = call("save_location", location_id=box.pk, name="Tray", parent_id=shelf.pk)

    assert result["full_name"] == "Shelf / Tray"
    assert AuditEvent.objects.count() == events + 1
    assert "Renamed Box to Tray" in last_event().summary
    assert "Moved Tray" in last_event().summary
    # "Tray" is taken under the old parent (the top level), not under the new one.
    other = make_location("Crate")
    make_location("Lid")
    moved = call("save_location", location_id=other.pk, name="Lid", parent_id=shelf.pk)
    assert moved["full_name"] == "Shelf / Lid"
    assert (
        call("save_location", location_id=box.pk, top_level=True)["parent_id"] is None
    )


def test_adjust_stock_keeps_a_label_and_full_amount_only_when_receiving() -> None:
    part = make_part(tracked_individually=True, unit="g")
    place = make_location()

    call(
        "adjust_stock",
        part_id=part.pk,
        delta="800",
        location_id=place.pk,
        label="SN 7",
        initial_quantity="1000",
    )
    spool = StockItem.objects.get(part_type=part)
    assert (spool.quantity, spool.initial_quantity, spool.label) == (
        800_000,
        1_000_000,
        "SN 7",
    )
    before = db_state()
    message = tool_error(
        "adjust_stock", part_id=part.pk, delta="-1", stock_item_id=spool.pk, label="x"
    )
    assert "only when receiving" in message
    assert db_state() == before

    lot = make_part()
    stock.receive(lot, place, 1)
    call("adjust_stock", part_id=lot.pk, delta="2", label="batch B")
    row = StockItem.objects.get(part_type=lot)
    assert (row.quantity, row.label) == (3, "batch B")


def test_adjust_stock_ignores_emptied_rows_when_picking_the_target() -> None:
    part = make_part()
    old = stock.receive(part, make_location(), 5)
    stock.set_quantity(old, 0)
    lot = stock.receive(part, make_location(), 5)

    call("adjust_stock", part_id=part.pk, delta="-2")

    lot.refresh_from_db()
    assert lot.quantity == 3


@pytest.mark.parametrize("change", [{"delta": "-10"}, {"set_to": "10"}])
def test_adjust_stock_tracked_item_by_location_asks_for_the_item(change) -> None:
    part = make_part(tracked_individually=True)
    place = make_location()
    stock.receive(part, place, 500)

    message = tool_error(
        "adjust_stock", part_id=part.pk, location_id=place.pk, **change
    )

    assert "stock_item_id" in message
    assert counters(part) == (500, 0)


def test_check_project_availability_reports_short_lines() -> None:
    project = planned((stocked(3), 10))

    check = call("check_project_availability", project_id=project.pk)

    assert check["project"]["short_lines"] == 1


def test_grease_for_a_job_is_on_the_shopping_list_until_bought_and_done() -> None:
    """The case this was built for: no minimum is set on the grease."""
    grease = stocked(3000, name="White lithium grease", unit="g")
    printer = make_part(name="3D printer", is_tool=True, tracked_individually=True)
    stock.receive(printer, make_location(), 1)

    job = call(
        "save_job",
        name="Lubricate",
        part_id=printer.pk,
        every_days=90,
        supplies=[{"part_id": grease.pk, "quantity": "5"}],
    )

    [item] = call("shopping_list")["items"]
    assert (item["part_id"], item["to_buy"]["amount"]) == (grease.pk, "2")
    [reason] = item["reasons"]
    assert (reason["why"], reason["job_id"], reason["tool_part_id"]) == (
        "maintenance job",
        job["id"],
        printer.pk,
    )

    stock.receive(grease, grease.stock_items.get().location, 10_000)
    assert call("shopping_list")["items"] == []
    result = call("complete_job", job_id=job["id"])

    assert (result["used"], result["short"]) == ("White lithium grease 5 g", [])
    today = timezone.localdate()
    assert result["job"]["due_on"] == (today + timedelta(days=90)).isoformat()
    assert counters(grease)[0] == 8000
    [listed] = call("list_jobs", part_id=printer.pk)["jobs"]
    assert listed["last_done"] == today.isoformat()
    assert call("list_jobs", due_only=True)["jobs"] == []

    undo(last_event())

    assert counters(grease)[0] == 13_000
    assert call("list_jobs")["jobs"][0]["due_on"] is None
    verify_clean()


# --- projects, shopping ticks, label codes -------------------------------------------


def test_update_project_changes_only_what_is_sent() -> None:
    project_id = call("create_project", name="Arm", lines=[], description=" Six axes ")[
        "id"
    ]

    renamed = call("update_project", project_id=project_id, name="Arm v2")

    assert (renamed["name"], renamed["description"]) == ("Arm v2", "Six axes")
    cleared = call("update_project", project_id=project_id, description="")
    assert (cleared["name"], cleared["description"]) == ("Arm v2", "")


def test_set_project_lines_is_one_event_and_releases_the_excess_hold() -> None:
    lowered, removed, kept, added = [stocked(10, name=n) for n in "ABCD"]
    project = planned((lowered, 8), (removed, 4), (kept, 1))
    reservations.reserve(project)
    events = AuditEvent.objects.count()

    call(
        "set_project_lines",
        project_id=project.pk,
        lines=[
            {"part_id": lowered.pk, "quantity": "3"},
            {"part_id": added.pk, "quantity": "2"},
        ],
        remove_part_ids=[removed.pk],
    )

    assert AuditEvent.objects.count() == events + 1
    assert dict(project.lines.values_list("part_type_id", "quantity")) == {
        lowered.pk: 3,
        kept.pk: 1,
        added.pk: 2,
    }
    assert [counters(p)[1] for p in (lowered, removed, kept, added)] == [3, 0, 1, 0]
    verify_clean()


def test_set_project_lines_with_a_refused_line_changes_nothing() -> None:
    part, other = stocked(5), stocked(5, name="Other")
    wrench = make_part(name="Wrench", is_tool=True)
    project = planned((part, 2), (other, 2))
    reservations.reserve(project)
    before = db_state()

    message = tool_error(
        "set_project_lines",
        project_id=project.pk,
        lines=[
            {"part_id": part.pk, "quantity": "1"},
            {"part_id": wrench.pk, "quantity": "1"},
        ],
        remove_part_ids=[other.pk],
    )

    assert "is a tool" in message
    assert db_state() == before


def test_set_shopping_tick_ticks_the_amount_to_buy_and_unticks() -> None:
    part = make_part(name="Screw", min_stock=4)

    call("set_shopping_tick", part_id=part.pk, ticked=True)

    assert ShoppingTick.objects.get(part=part).amount == 4
    assert call("shopping_list")["items"][0]["ticked"] is True
    call("set_shopping_tick", part_id=part.pk, ticked=False)
    assert call("shopping_list")["items"][0]["ticked"] is False
    assert not ShoppingTick.objects.exists()
    unlisted = stocked(5, name="Plenty")
    assert "not on the shopping list" in tool_error(
        "set_shopping_tick", part_id=unlisted.pk, ticked=True
    )


def test_find_by_code_says_what_each_kind_of_label_points_to() -> None:
    part = stocked(3, name="PLA")
    item = part.stock_items.get()

    found = call("find_by_code", code=f" {part.code.lower()} ")
    assert (found["kind"], found["part"]["id"]) == ("part", part.pk)
    found = call("find_by_code", code=item.location.code)
    assert (found["kind"], found["location"]["id"]) == ("location", item.location_id)
    found = call("find_by_code", code=item.code)
    assert (found["stock_item"]["id"], found["part"]["id"]) == (item.pk, part.pk)
    assert "Nothing here" in tool_error("find_by_code", code="PAAAAAAAA")
