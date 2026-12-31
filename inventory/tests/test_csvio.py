import csv
import io

import pytest
from django.core.management import call_command

from audit.context import ActorContext, use_actor
from audit.models import AuditEvent
from inventory import csvio
from inventory.models import (
    AttributeDefinition,
    Category,
    Location,
    PartType,
    StockItem,
)
from inventory.services import catalog, locations, stock
from inventory.tests.factories import make_part, make_photo
from inventory.units import UNITS
from projects.models import Project, ProjectLine

pytestmark = pytest.mark.django_db

PARTS_HEADER = (
    "category,name,unit,tracked_individually,min_stock,supplier_url,price,notes"
)


def to_bytes(rows: list[list[str]]) -> bytes:
    buffer = io.StringIO()
    csv.writer(buffer).writerows(rows)
    return buffer.getvalue().encode()


def exported(rows) -> bytes:
    return to_bytes(list(rows))


def parsed(rows) -> list[list[str]]:
    return list(csv.reader(io.StringIO(exported(rows).decode())))


def run(kind: str, data: bytes) -> csvio.ImportPlan:
    return csvio.apply_import(
        data, kind, expected_sha256=csvio.plan_import(data, kind).sha256
    )


def parts_file(*rows: str, header: str = PARTS_HEADER) -> bytes:
    return ("\n".join([header, *rows]) + "\n").encode()


@pytest.fixture
def shop():
    """A category with attributes, parts, nested locations and stock, built via services."""
    cat = catalog.create_category("Fasteners")
    catalog.add_attribute(cat, "thread", "Thread", "text")
    catalog.add_attribute(cat, "length", "Length", "integer", required=False)
    catalog.add_attribute(cat, "pitch", "Pitch", "decimal")
    catalog.add_attribute(cat, "coated", "Coated", "bool")
    bolt = catalog.create_part_type(
        cat,
        "Bolt M3",
        "count",
        {"thread": "M3", "length": "-8", "pitch": "0.5", "coated": "yes"},
        min_stock=10,
        supplier_url="https://example.com/bolt",
        price_micros=1_250_000,
        notes="zinc",
    )
    wire = catalog.create_part_type(cat, "Wire", "m", {}, min_stock=2500)
    filament = catalog.create_part_type(
        catalog.create_category("Filament"),
        "PLA",
        "g",
        {},
        tracked_individually=True,
    )
    bin_a3 = locations.ensure_path(["Shop", "Shelf 2", "Bin A3"])
    shelf = locations.ensure_path(["Shop", "Shelf 1"])
    stock.receive(bolt, bin_a3, 40)
    stock.receive(wire, shelf, 12_500)  # 12.5 m
    stock.receive(filament, shelf, 750_000, label="spool 1", initial_quantity=1_000_000)
    stock.receive(filament, shelf, 1_000_000, label="spool 2")
    return {"bolt": bolt, "wire": wire, "filament": filament, "bin": bin_a3}


def wipe() -> None:
    StockItem.objects.all().delete()
    PartType.objects.all().delete()
    for loc in sorted(Location.objects.all(), key=lambda loc: -len(loc.path)):
        loc.delete()
    Category.objects.all().delete()


def snapshot_parts():
    return sorted(
        (
            p.category.name,
            p.name,
            p.unit,
            p.tracked_individually,
            p.min_stock,
            p.supplier_url,
            p.price_micros,
            p.notes,
            # an empty database recreates attributes as text, so compare the text form
            tuple(sorted((k, str(v).lower()) for k, v in p.attributes.items())),
            p.on_hand,
        )
        for p in PartType.objects.select_related("category")
    )


def snapshot_stock():
    return sorted(
        (i.part_type.name, i.location.path.count("/"), i.quantity, i.label)
        for i in StockItem.objects.select_related("part_type", "location")
    )


def test_round_trip_into_empty_database(shop):
    parts_csv = exported(csvio.export_parts())
    stock_csv = exported(csvio.export_stock())
    before_parts, before_stock = snapshot_parts(), snapshot_stock()
    wipe()
    assert not Location.objects.exists()

    run("parts", parts_csv)
    run("stock", stock_csv)

    assert snapshot_parts() == before_parts
    assert snapshot_stock() == before_stock
    paths = {i.location.path for i in StockItem.objects.select_related("location")}
    assert len(paths) == 2
    assert Location.objects.filter(
        name="Bin A3", parent__name="Shelf 2", parent__parent__name="Shop"
    ).exists()
    call_command("verify_stock")


def test_reimport_with_codes_is_idempotent(shop):
    data = exported(csvio.export_stock())
    parts = exported(csvio.export_parts())
    events = AuditEvent.objects.count()
    items = snapshot_stock()

    plan = csvio.plan_import(data, "stock")
    assert plan.ok and plan.changes == 0
    run("stock", data)
    run("parts", parts)

    assert snapshot_stock() == items
    assert AuditEvent.objects.count() == events  # nothing changed: no event
    call_command("verify_stock")


def test_csv_round_trip_keeps_the_tool_flag(db):
    """A tool must not come back from an export as a consumable part."""
    category = catalog.create_category("Hand tools")
    catalog.create_part_type(category, "Torque wrench", "count", {}, is_tool=True)
    data = exported(csvio.export_parts())
    wipe()

    run("parts", data)

    assert PartType.objects.get(name="Torque wrench").is_tool


def test_csv_round_trip_keeps_every_unit(db):
    """Each unit's code (and label) must be read back with the same scale."""
    category = catalog.create_category("Supplies")
    shelf = locations.ensure_path(["Shop", "Shelf 1"])
    for code, unit in UNITS.items():
        smallest_more = 1 if unit.scale > 1 else 0  # the unit's last decimal place
        part = catalog.create_part_type(
            category, code, code, {}, min_stock=2 * unit.scale + smallest_more
        )
        stock.receive(part, shelf, 12 * unit.scale + smallest_more)
    parts_csv = exported(csvio.export_parts())
    stock_csv = exported(csvio.export_stock())
    before_parts, before_stock = snapshot_parts(), snapshot_stock()
    labelled = parsed(csvio.export_parts())
    for row in labelled[1:]:
        row[2] = UNITS[row[2]].label.upper()

    for data, kind in (
        (parts_csv, "parts"),
        (to_bytes(labelled), "parts"),
        (stock_csv, "stock"),
    ):
        plan = csvio.plan_import(data, kind)
        assert plan.ok and plan.changes == 0, plan.errors

    wipe()
    run("parts", to_bytes(labelled))
    run("stock", stock_csv)

    assert snapshot_parts() == before_parts
    assert snapshot_stock() == before_stock
    call_command("verify_stock")


def test_csv_round_trip_keeps_a_partly_used_bottle(db):
    """An export must not refill a bottle, nor give a full amount to one without."""
    category = catalog.create_category("Supplies")
    oil = catalog.create_part_type(
        category,
        "Oil",
        "fl_oz",
        {},
        tracked_individually=True,
        container="bottle",
        container_size=24_000_000,
    )
    shelf = locations.ensure_path(["Shop"])
    stock.receive(oil, shelf, 10_000_000)
    stock.receive(oil, shelf, 24_000_000)
    stock.receive(oil, shelf, 30_000_000, use_container_size=False)

    def bottles():
        part = PartType.objects.get(name="Oil")
        rows = StockItem.objects.values_list("quantity", "initial_quantity")
        return part.container, part.container_size, sorted(rows, key=str)

    before = bottles()
    parts_csv = exported(csvio.export_parts())
    stock_csv = exported(csvio.export_stock())
    for data, kind in ((parts_csv, "parts"), (stock_csv, "stock")):
        plan = csvio.plan_import(data, kind)
        assert plan.ok and plan.changes == 0, plan.errors

    wipe()
    run("parts", parts_csv)
    run("stock", stock_csv)

    assert bottles() == before


def test_a_file_without_full_amount_receives_full_size_containers(db):
    """Older files get the part's size, and the preview refuses more than it holds."""
    category = catalog.create_category("Supplies")
    catalog.create_part_type(
        category, "Oil", "ml", {}, tracked_individually=True, container_size=500_000_000
    )

    def old(quantity):
        row = ["Supplies", "Oil", "Shop", quantity, "", ""]
        return to_bytes([csvio.STOCK_COLUMNS[:6], row])

    assert csvio.plan_import(old("501"), "stock").errors
    run("stock", old("200"))
    assert StockItem.objects.get().initial_quantity == 500_000_000


def test_a_new_row_cannot_hold_more_than_its_full_amount(db):
    category = catalog.create_category("Supplies")
    catalog.create_part_type(
        category, "Oil", "ml", {}, tracked_individually=True, container_size=500_000_000
    )
    row = ["Supplies", "Oil", "Shop", "25", "", "", "", "24"]
    data = to_bytes([csvio.STOCK_COLUMNS, row])

    plan = csvio.plan_import(data, "stock")
    assert plan.errors
    with pytest.raises(csvio.ImportConflict):
        csvio.apply_import(data, "stock", expected_sha256=plan.sha256)
    assert not StockItem.objects.exists()


def test_known_code_sets_quantity_and_unknown_code_adds(shop):
    item = StockItem.objects.get(part_type=shop["bolt"])
    rows = parsed(csvio.export_stock())
    for row in rows[1:]:
        if row[1] == "Bolt M3":
            row[3] = "55"
    run("stock", to_bytes(rows))
    item.refresh_from_db()
    assert item.quantity == 55
    shop["bolt"].refresh_from_db()
    assert shop["bolt"].on_hand == 55

    call_command("verify_stock")


def test_codeless_rows_may_only_create_new_lots(shop):
    merge = to_bytes(
        [
            csvio.STOCK_COLUMNS[:6],
            ["Fasteners", "bolt m3", "Shop > Shelf 2 > Bin A3", "5", "", ""],
        ]
    )
    plan = csvio.plan_import(merge, "stock")
    assert plan.errors[0].line == 2 and "code column" in plan.errors[0].text
    with pytest.raises(csvio.ImportConflict):
        run("stock", merge)
    unknown_code = merge.replace(b",,\r\n", b",,NOSUCHCODE\r\n")
    assert csvio.plan_import(unknown_code, "stock").errors

    # A new location is fine, but a second codeless row for the same new lot is not.
    fresh = ["Fasteners", "Bolt M3", "Shop > Shelf 9", "5", "", ""]
    assert csvio.plan_import(to_bytes([csvio.STOCK_COLUMNS[:6], fresh]), "stock").ok
    twice = csvio.plan_import(
        to_bytes([csvio.STOCK_COLUMNS[:6], fresh, fresh]), "stock"
    )
    assert [e.line for e in twice.errors] == [3]
    run("stock", to_bytes([csvio.STOCK_COLUMNS[:6], fresh]))
    assert StockItem.objects.get(location__name="Shelf 9").quantity == 5
    assert (
        StockItem.objects.get(part_type=shop["bolt"], location=shop["bin"]).quantity
        == 40
    )
    # Running the same codeless file again would double it, so it is refused now.
    assert csvio.plan_import(to_bytes([csvio.STOCK_COLUMNS[:6], fresh]), "stock").errors
    call_command("verify_stock")


def test_code_of_another_part_or_location_is_an_error(shop):
    item = StockItem.objects.get(part_type=shop["bolt"])
    other_part = to_bytes(
        [
            csvio.STOCK_COLUMNS[:6],
            ["Fasteners", "Wire", "Shop > Shelf 1", "1", "", item.code],
        ]
    )
    other_place = to_bytes(
        [
            csvio.STOCK_COLUMNS[:6],
            ["Fasteners", "Bolt M3", "Shop > Shelf 1", "1", "", item.code],
        ]
    )
    for data in (other_part, other_place):
        plan = csvio.plan_import(data, "stock")
        assert not plan.ok and plan.errors[0].line == 2


def test_bad_row_rejects_whole_import_with_line_number(db):
    data = parts_file(
        "Tools,Hammer,count,,,,,",
        "Tools,Saw,count,,,,,",
        "Tools,Drill,furlongs,,,,,",
    )
    plan = csvio.plan_import(data, "parts")
    assert [e.line for e in plan.errors] == [4]
    with pytest.raises(csvio.ImportConflict) as exc:
        csvio.apply_import(data, "parts", expected_sha256=plan.sha256)
    assert exc.value.errors[0].line == 4
    assert not PartType.objects.exists() and not Category.objects.exists()
    assert not AuditEvent.objects.exists()


def test_import_writes_one_audit_event_with_source_import(user, db):
    data = parts_file(
        "Tools,Hammer,count,,,,,",
        "Tools,Saw,count,,,,,",
        "Paint,Red,g,,,,,",
    )
    ctx = ActorContext(user.pk, user.username, None, "", "web", False)
    with use_actor(ctx):
        run("parts", data)
    event = AuditEvent.objects.get()
    assert event.source == "import" and event.action == "import"
    assert event.user_id == user.pk
    assert event.changes.filter(model="inventory.PartType", op="create").count() == 3
    assert event.changes.filter(model="inventory.Category", op="create").count() == 2


def test_stock_import_is_one_event_and_keeps_counters_exact(shop):
    wipe_stock = exported(csvio.export_stock())
    StockItem.objects.all().delete()
    PartType.objects.update(on_hand=0)
    before = AuditEvent.objects.count()
    run("stock", wipe_stock)
    assert AuditEvent.objects.count() == before + 1
    assert AuditEvent.objects.latest("id").source == "import"
    call_command("verify_stock")


def test_units_are_converted_by_the_units_module(db):
    data = parts_file("Mat,Resin,g,,1.5,,0.000001,", "Mat,Rope,m,,2,,12.5,")
    run("parts", data)
    resin = PartType.objects.get(name="Resin")
    assert resin.min_stock == 1500 and resin.price_micros == 1
    assert PartType.objects.get(name="Rope").price_micros == 12_500_000
    too_precise = parts_file("Mat,Dust,g,,0.0001,,,")
    assert "decimal places" in csvio.plan_import(too_precise, "parts").errors[0].text
    negative = parts_file("Mat,Dust,count,,-1,,,")
    assert csvio.plan_import(negative, "parts").errors
    assert csvio.plan_import(parts_file("Mat,Dust,count,,,,-1,"), "parts").errors


def test_existing_part_update_keeps_unlisted_attributes_and_photo(shop):
    bolt = shop["bolt"]
    photo = make_photo(bolt, is_primary=True)
    rows = parsed(csvio.export_parts())
    header = rows[0]
    for row in rows[1:]:
        if row[1] == "Bolt M3":
            row[header.index("notes")] = "stainless"
    run("parts", to_bytes(rows))
    bolt.refresh_from_db()
    assert bolt.notes == "stainless"
    assert bolt.attributes["thread"] == "M3"
    photo.refresh_from_db()
    assert photo.removed_at is None and photo.is_primary
    assert bolt.photos.filter(removed_at__isnull=True).count() == 1

    # A file without attribute columns does not strip stored attributes.
    run("parts", parts_file("Fasteners,Bolt M3,count,,10,,,rusty"))
    bolt.refresh_from_db()
    assert bolt.notes == "rusty" and bolt.attributes["thread"] == "M3"


def test_attribute_values_are_validated_and_new_keys_become_text(shop):
    header = PARTS_HEADER + ",attr:length,attr:color"
    bad = parts_file("Fasteners,Nut,count,,,,,,abc,red", header=header)
    errors = csvio.plan_import(bad, "parts").errors
    assert errors and "length" in errors[0].text
    assert not Category.objects.filter(name="Nothing").exists()

    run("parts", parts_file("Fasteners,Nut,count,,,,,,7,red", header=header))
    nut = PartType.objects.get(name="Nut")
    assert nut.attributes == {"length": 7, "color": "red"}
    defn = AttributeDefinition.objects.get(category=nut.category, key="color")
    assert defn.type == "text"


def test_new_category_attribute_columns_create_text_attributes(db):
    header = PARTS_HEADER + ",attr:voltage"
    run("parts", parts_file("Chips,LM7805,count,,,,,,5V", header=header))
    part = PartType.objects.get()
    assert part.attributes == {"voltage": "5V"}
    assert part.category.attribute_definitions.get().type == "text"


def test_retired_attribute_keys_are_not_exported_or_reused(shop):
    defn = AttributeDefinition.objects.get(key="thread")
    catalog.delete_attribute(defn)  # stored "M3" stays on the part, hidden
    rows = parsed(csvio.export_parts())
    assert "attr:thread" not in rows[0]
    assert all("M3" not in row for row in rows)

    header = PARTS_HEADER + ",attr:thread"
    data = parts_file("Fasteners,Nut,count,,,,,,M4", header=header)
    errors = csvio.plan_import(data, "parts").errors
    assert errors and "thread" in errors[0].text


def test_export_neutralises_formulas_but_not_numbers(db):
    cat = catalog.create_category("=cmd")
    catalog.add_attribute(cat, "offset", "Offset", "integer")
    catalog.add_attribute(cat, "note", "Note", "text")
    catalog.create_part_type(
        cat, "@SUM(1)", "count", {"offset": -5, "note": "+1"}, notes="-2+3"
    )
    rows = parsed(csvio.export_parts())
    header, row = rows[0], rows[1]
    assert row[0] == "'=cmd" and row[1] == "'@SUM(1)"
    assert row[header.index("notes")] == "'-2+3"
    assert row[header.index("attr:note")] == "'+1"
    assert row[header.index("attr:offset")] == "-5"  # a number stays a number
    stock_rows = parsed(csvio.export_stock())
    assert len(stock_rows) == 1  # header only

    # The escape is undone on import so the round trip is exact; plain formulas stay data.
    wipe()
    run("parts", to_bytes(rows))
    part = PartType.objects.get()
    assert part.name == "@SUM(1)" and part.category.name == "=cmd"
    assert part.attributes == {"offset": "-5", "note": "+1"}  # recreated as text
    run("parts", parts_file('Evil,=1+1,count,,,,,"=HYPERLINK(""http://x"")"'))
    evil = PartType.objects.get(category__name="Evil")
    assert evil.name == "=1+1" and evil.notes.startswith("=HYPERLINK")


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        (b"\xff\xfe bad", "UTF-8"),
        (b"category,name,unit\nA,B\x00,count\n", "NUL"),
        (b"", "empty"),
        (b"   \n\n", "empty"),
        (b"category,name,unit\n", "no data rows"),
        (b"category,name,unit,name\nA,B,count,C\n", "more than once"),
        (b"category,name,unit,Name\nA,B,count,C\n", "more than once"),
        (b"category,name,unit,bogus\nA,B,count,C\n", "Unknown column"),
        (b"category,name\nA,B\n", "Missing required"),
        (b"category,name,unit,attr:bad key\nA,B,count,C\n", "Invalid column"),
        (b"category,name,unit,attr:x,attr:x\nA,B,count,1,2\n", "more than once"),
        (b'category,name,unit\nA,"B,count\n', "line"),
    ],
)
def test_unreadable_files_report_a_clear_file_error(data, fragment):
    plan = csvio.plan_import(data, "parts")
    assert not plan.ok
    assert plan.errors[0].line == 0
    assert fragment.lower() in plan.errors[0].text.lower()
    assert not PartType.objects.exists()


def test_bom_and_alternate_delimiters_are_accepted(db):
    plan = csvio.plan_import("﻿category;name;unit\nTools;Saw;count\n".encode(), "parts")
    assert plan.ok and plan.counts["create"] == 1
    tabs = csvio.plan_import(b"category\tname\tunit\nTools\tSaw\tcount\n", "parts")
    assert tabs.ok
    # Only , ; and tab are considered; a pipe-separated file is one unknown column.
    assert not csvio.plan_import(b"category|name|unit\nA|B|count\n", "parts").ok


def test_wrong_cell_count_and_huge_cells_are_row_errors(db):
    data = (
        PARTS_HEADER + "\nA,B,count\n"
        "A,C,count,,,,," + "x" * (csvio.MAX_CELL_CHARS + 1) + "\n"
        "A,D,count,,,,,fine\n"
    ).encode()
    plan = csvio.plan_import(data, "parts")
    assert [e.line for e in plan.errors] == [2, 3]
    assert plan.counts["create"] == 1


def test_size_row_and_column_caps(db, monkeypatch):
    big = parts_file("A,B,count,,,,,") + b"#" * csvio.MAX_BYTES
    assert "larger" in csvio.plan_import(big, "parts").errors[0].text
    monkeypatch.setattr(csvio, "MAX_ROWS", 2)
    many = parts_file("A,B,count,,,,,", "A,C,count,,,,,", "A,D,count,,,,,")
    assert "more than 2 rows" in csvio.plan_import(many, "parts").errors[0].text
    monkeypatch.setattr(csvio, "MAX_COLUMNS", 3)
    assert (
        "columns"
        in csvio.plan_import(parts_file("A,B,count,,,,,"), "parts").errors[0].text
    )


def test_duplicate_rows_in_one_file_are_rejected(db):
    plan = csvio.plan_import(
        parts_file("Tools,Saw,count,,,,,", "tools,SAW,count,,,,,"), "parts"
    )
    assert plan.errors[0].line == 3 and "line 2" in plan.errors[0].text


def test_unit_and_tracking_cannot_change_once_stock_exists(shop):
    data = parts_file("Fasteners,Bolt M3,m,,,,,")
    plan = csvio.plan_import(data, "parts")
    assert "stock exists" in plan.errors[0].text
    free = make_part(shop["bolt"].category, "Spare", unit="count")
    plan = csvio.plan_import(parts_file(f"Fasteners,{free.name},g,,,,,"), "parts")
    assert plan.ok and plan.counts["update"] == 1


def test_supplier_url_scheme_is_checked(db):
    plan = csvio.plan_import(parts_file("A,B,count,,,javascript:alert(1),,"), "parts")
    assert plan.errors and "supplier_url" in plan.errors[0].text


def test_stock_rows_need_known_parts_and_sane_paths(shop):
    header = list(csvio.STOCK_COLUMNS[:6])
    rows = [
        header,
        ["Fasteners", "Ghost", "Shop", "1", "", ""],
        ["Fasteners", "Bolt M3", "Shop >  > Bin", "1", "", ""],
        ["Fasteners", "Bolt M3", "Shop", "1.5", "", ""],
        ["Fasteners", "Bolt M3", "Shop", "0", "", ""],
        ["Fasteners", "Bolt M3", "x" * 101, "1", "", ""],
        ["Fasteners", "Bolt M3", "Shop", "1", "", "ZZZ"],
        ["Fasteners", "Bolt M3", "Shop", "1", "", "ZZZ"],
    ]
    plan = csvio.plan_import(to_bytes(rows), "stock")
    by_line = {r.line: r.status for r in plan.rows}
    assert by_line == {
        2: "error",
        3: "error",
        4: "error",
        5: "skip",
        6: "error",
        7: "create",
        8: "error",
    }


def test_tracked_parts_get_one_instance_per_row(shop):
    rows = [
        csvio.STOCK_COLUMNS[:6],
        ["Filament", "PLA", "Shop > Shelf 1", "500", "a", ""],
        ["Filament", "PLA", "Shop > Shelf 1", "500", "b", ""],
    ]
    run("stock", to_bytes(rows))
    assert StockItem.objects.filter(part_type=shop["filament"]).count() == 4
    call_command("verify_stock")


def reserve(part, amount):
    project = Project.objects.create(name="Build")
    ProjectLine.objects.create(
        project=project, part_type=part, quantity=amount, reserved=amount
    )
    PartType.objects.filter(pk=part.pk).update(reserved=amount)


def test_reducing_below_reserved_is_reported_at_preview_and_writes_nothing(shop):
    bolt = shop["bolt"]
    reserve(bolt, 30)
    rows = parsed(csvio.export_stock())
    for row in rows[1:]:
        if row[1] == "Bolt M3":
            row[3] = "5"  # below the 30 that the project holds
        elif row[1] == "Wire":
            row[3] = "99"
    data = to_bytes(rows)
    plan = csvio.plan_import(data, "stock")
    assert "reserved" in plan.errors[0].text
    events = AuditEvent.objects.count()
    with pytest.raises(csvio.ImportConflict) as exc:
        run("stock", data)
    assert exc.value.errors[0].line >= 2
    assert StockItem.objects.get(part_type=shop["wire"]).quantity == 12_500
    assert AuditEvent.objects.count() == events
    call_command("verify_stock")


def test_reserved_check_counts_the_parts_other_lots(shop):
    bolt = shop["bolt"]
    stock.receive(bolt, locations.ensure_path(["Shop", "Shelf 1"]), 20)  # 60 in total
    reserve(bolt, 30)
    rows = parsed(csvio.export_stock())
    for row in rows[1:]:
        if row[1] == "Bolt M3" and row[2].endswith("Bin A3"):
            row[3] = "10"  # 10 + 20 = 30: exactly the reserved amount
    assert csvio.plan_import(to_bytes(rows), "stock").ok
    for row in rows[1:]:
        if row[1] == "Bolt M3" and row[2].endswith("Bin A3"):
            row[3] = "9"
    assert csvio.plan_import(to_bytes(rows), "stock").errors


def test_stale_preview_is_refused_at_apply_time(shop):
    data = to_bytes(
        [
            csvio.STOCK_COLUMNS[:6],
            ["Fasteners", "Wire", "Shop > New Shelf", "1", "", ""],
        ]
    )
    plan = csvio.plan_import(data, "stock")
    assert plan.ok
    StockItem.objects.filter(part_type=shop["wire"]).delete()
    PartType.objects.filter(pk=shop["wire"].pk).delete()  # the referenced part is gone
    events = AuditEvent.objects.count()
    with pytest.raises(csvio.ImportConflict):
        csvio.apply_import(data, "stock", expected_sha256=plan.sha256)
    assert not Location.objects.filter(name="New Shelf").exists()
    assert AuditEvent.objects.count() == events


def test_apply_refuses_a_file_that_differs_from_the_preview(db):
    data = parts_file("Tools,Saw,count,,,,,")
    sha = csvio.plan_import(data, "parts").sha256
    with pytest.raises(csvio.ImportConflict):
        csvio.apply_import(
            parts_file("Tools,Other,count,,,,,"), "parts", expected_sha256=sha
        )
    assert not PartType.objects.exists()


def test_read_only_actor_cannot_import(db):
    data = parts_file("Tools,Saw,count,,,,,")
    ctx = ActorContext(None, "token", 1, "t", "mcp", True)
    with use_actor(ctx), pytest.raises(Exception, match="read-only"):
        run("parts", data)
    assert not PartType.objects.exists()


def test_exports_cover_locations_and_project_lines(shop):
    project = Project.objects.create(name="=Build")
    ProjectLine.objects.create(project=project, part_type=shop["wire"], quantity=1500)
    lines = parsed(csvio.export_project_lines())
    assert lines[0][:4] == ["project", "status", "category", "part"]
    assert lines[1][0] == "'=Build" and lines[1][4] == "1.5"
    paths = [row[0] for row in parsed(csvio.export_locations())[1:]]
    assert "Shop > Shelf 2 > Bin A3" in paths


def test_part_export_has_no_photo_columns(shop):
    make_photo(shop["bolt"])
    assert not [c for c in parsed(csvio.export_parts())[0] if "photo" in c.lower()]


WEIRD = ["'=weird", "'-5", "'+x", " =1+1", "\n=1+1", "''@x", "' =1+1", "=1+1", "'plain"]


def test_escaping_is_invertible_for_names_notes_and_text_attributes(db):
    cat = catalog.create_category("Odd")
    catalog.add_attribute(cat, "tag", "Tag", "text")
    for value in WEIRD:
        catalog.create_part_type(
            cat, value, "count", {"tag": value.strip()}, notes=value
        )
    rows = list(csvio.export_parts())
    for row in rows[1:]:
        assert not row[1].startswith(("=", "+", "-", "@"))  # nothing is a live formula
    data = exported(iter(rows))
    plan = csvio.plan_import(data, "parts")
    assert plan.ok and plan.changes == 0, plan.rows
    before = snapshot_parts()
    run("parts", data)
    assert snapshot_parts() == before


def test_escaped_parts_survive_an_empty_database_round_trip(db):
    cat = catalog.create_category("Odd")
    for value in WEIRD:
        catalog.create_part_type(cat, value, "count", {}, notes=value)
    data = exported(csvio.export_parts())
    before = snapshot_parts()
    wipe()
    run("parts", data)
    assert snapshot_parts() == before


def test_hand_written_apostrophe_formula_is_unescaped(db):
    run("parts", parts_file("Odd,'=x,count,,,,,'=y"))
    part = PartType.objects.get()
    assert part.name == "=x" and part.notes == "=y"


def test_changing_rows_are_capped_but_unchanged_rows_are_not(db, monkeypatch):
    assert csvio.MAX_CHANGES == 2000
    monkeypatch.setattr(csvio, "MAX_CHANGES", 2)
    three = parts_file("A,P1,count,,,,,", "A,P2,count,,,,,", "A,P3,count,,,,,")
    plan = csvio.plan_import(three, "parts")
    assert not plan.ok and plan.errors[0].line == 0
    assert (
        "too many changes" in plan.errors[0].text
        and "(3, max 2)" in plan.errors[0].text
    )
    with pytest.raises(csvio.ImportConflict):
        csvio.apply_import(three, "parts", expected_sha256=plan.sha256)
    assert not PartType.objects.exists()

    two = parts_file("A,P1,count,,,,,", "A,P2,count,,,,,")
    run("parts", two)
    # P1 and P2 are unchanged now, so a third row is only one change: under the cap.
    ok = parts_file("A,P1,count,,,,,", "A,P2,count,,,,,", "A,P3,count,,,,,")
    assert csvio.plan_import(ok, "parts").ok


def test_stock_import_reuses_locations_that_differ_only_in_case(shop):
    before = Location.objects.count()
    row = ["Fasteners", "Wire", "shop > shelf 2 > BIN A3", "1"]
    run("stock", to_bytes([csvio.STOCK_COLUMNS[:4], row]))
    assert Location.objects.count() == before


def test_untouched_export_imports_after_adding_a_required_attribute(shop):
    catalog.add_attribute(
        shop["bolt"].category, "volt", "Volt", "integer", required=True
    )
    data = exported(csvio.export_parts())
    plan = csvio.plan_import(data, "parts")
    assert plan.ok and plan.changes == 0, plan.rows
    # An actual change to such a part still needs the required value.
    edited = data.replace(b"zinc", b"brass")
    assert "volt: required" in csvio.plan_import(edited, "parts").errors[0].text


def test_stock_export_of_a_deep_location_tree_imports_again(shop):
    deep = locations.ensure_path([f"L{i}" for i in range(12)])
    stock.receive(shop["bolt"], deep, 1)
    plan = csvio.plan_import(exported(csvio.export_stock()), "stock")
    assert plan.ok and plan.changes == 0, plan.rows


def test_stock_import_never_adds_to_a_lot_the_preview_called_new(shop):
    stock.receive(shop["bolt"], locations.ensure_path(["ς"]), 1)  # final sigma
    row = ["Fasteners", "Bolt M3", "Σ", "2"]  # capital sigma
    run("stock", to_bytes([csvio.STOCK_COLUMNS[:4], row]))
    assert StockItem.objects.get(location__name="ς").quantity == 1


def test_stock_import_finds_the_case_variant_that_holds_the_child(shop):
    locations.ensure_path(["Bench"])
    lower = locations.create_location("bench")
    locations.create_location("Spare", lower)
    before = Location.objects.count()
    row = ["Fasteners", "Wire", "BENCH > Spare", "1"]
    run("stock", to_bytes([csvio.STOCK_COLUMNS[:4], row]))
    assert Location.objects.count() == before


def test_stock_preview_flags_a_path_too_deep_to_store(shop):
    def rows(depth):
        path = " > ".join(["x"] * depth)
        return to_bytes([csvio.STOCK_COLUMNS[:4], ["Fasteners", "Wire", path, "1"]])

    assert "too deeply" in csvio.plan_import(rows(150), "stock").errors[0].text
    run("stock", rows(30))  # what the preview accepts, confirm can store


def test_non_ascii_names_are_matched_the_way_the_database_lowers_them(db):
    """PostgreSQL's LOWER() folds "Ü" (SQLite's does not), and the plan must agree with it."""
    catalog.create_part_type(catalog.create_category("Übrig"), "Écrou", "count", {})
    run(
        "parts", parts_file("übrig,écrou,count,,,,,")
    )  # a wrong plan hits the unique index


def test_part_mark_round_trips_and_a_file_without_the_column_keeps_it(shop):
    catalog.update_part_type(shop["bolt"], mark="bolt")
    exported_parts = exported(csvio.export_parts())
    wipe()

    run("parts", exported_parts)
    assert PartType.objects.get(name="Bolt M3").mark == "bolt"

    old_file = parts_file("Fasteners,Bolt M3,count,,,,,new note")
    run("parts", old_file)
    bolt = PartType.objects.get(name="Bolt M3")
    assert (bolt.mark, bolt.notes) == ("bolt", "new note")

    bad = parts_file("Fasteners,Nail,count,nail", header="category,name,unit,mark")
    assert "mark" in csvio.plan_import(bad, "parts").errors[0].text


def test_stock_import_summary_describes_the_whole_file() -> None:
    cat = catalog.create_category("Fasteners")
    for name in ("Bolt", "Nut"):
        catalog.create_part_type(cat, name, "count", {})
    run(
        "stock",
        parts_file(
            "Fasteners,Bolt,3,Shed",
            "Fasteners,Nut,4,Shed",
            header="category,part,quantity,location_path",
        ),
    )
    event = AuditEvent.objects.latest("id")
    assert event.summary == "CSV import of stock: 2 created, 0 updated"


def test_stock_file_amounts_in_another_unit_are_converted(shop):
    wire = shop["wire"]  # 12.5 m at Shop > Shelf 1
    item = wire.stock_items.get()
    header = list(csvio.STOCK_COLUMNS[:7])

    def line(quantity, unit):
        row = ["Fasteners", "Wire", "Shop > Shelf 1", quantity, "", item.code, unit]
        return to_bytes([header, row])

    # A file written when the part was kept in another unit still means what it said.
    assert csvio.plan_import(line("1250", "cm"), "stock").rows[0].status == "unchanged"
    run("stock", line("1000 mm", "cm"))  # the suffix wins over the column

    item.refresh_from_db()
    assert item.quantity == 1000
