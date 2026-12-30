"""Undo engine against the real services (PLAN 2.6, S14).

Every stock or project undo ends with `verify_clean()`: the cached counters must still match
the rows and no CHECK may have been bypassed.
"""

import io

import pytest
from django.core.exceptions import PermissionDenied
from django.core.files.storage import default_storage

from audit.context import ActorContext, use_actor
from audit.models import AuditChange, AuditEvent
from audit.recorder import snapshot
from audit.undo import AlreadyUndone, UndoConflict, undo
from inventory.models import Category, Location, PartPhoto, PartType, StockItem
from inventory.services import catalog, locations, stock
from inventory.services import photos as photo_service
from inventory.tests.factories import (
    make_category,
    make_location,
    make_part,
    make_stock,
)
from inventory.tests.test_photo_processing import image_bytes
from projects.models import Consumption, Project, ProjectLine
from projects.services import projects as project_service
from projects.services import reservations
from projects.tests.helpers import (
    counters,
    planned,
    run_together,
    stocked,
    verify_clean,
)

pytestmark = pytest.mark.django_db

READ_ONLY = ActorContext(1, "viewer", None, "", "web", True)


def last_event() -> AuditEvent:
    return AuditEvent.objects.latest("id")


def event_count() -> int:
    return AuditEvent.objects.count()


def photo_upload(i: int):
    return io.BytesIO(image_bytes(color=(i * 40 % 256, i * 9 % 256, 77)))


def two_photos(part: PartType) -> tuple[PartPhoto, PartPhoto]:
    first = photo_service.add_photo(part, photo_upload(1))
    second = photo_service.add_photo(part, photo_upload(2))
    return first, second


def live_primary(part: PartType) -> list[int]:
    return list(
        PartPhoto.objects.filter(
            part_type=part, is_primary=True, removed_at__isnull=True
        ).values_list("pk", flat=True)
    )


# --- stock ---------------------------------------------------------------------------


def test_undo_receive_into_new_lot_removes_the_lot_and_the_stock() -> None:
    part = stocked(5)
    item = stock.receive(part, make_location(), 7)
    assert counters(part) == (12, 0)

    undo(last_event())

    assert not StockItem.objects.filter(pk=item.pk).exists()
    assert counters(part) == (5, 0)
    verify_clean()


def test_undo_receive_into_existing_lot_restores_the_quantity() -> None:
    part = stocked(5)
    item = StockItem.objects.get(part_type=part)
    stock.receive(part, item.location, 3)

    undo(last_event())

    item.refresh_from_db()
    assert item.quantity == 5
    assert counters(part) == (5, 0)
    verify_clean()


def test_undo_adjust_restores_quantity_and_on_hand() -> None:
    part = stocked(10)
    item = StockItem.objects.get(part_type=part)
    stock.adjust(item, -4)

    undo(last_event())

    item.refresh_from_db()
    assert item.quantity == 10
    assert counters(part) == (10, 0)
    verify_clean()


def test_undo_set_quantity_restores_the_old_count() -> None:
    part = stocked(10)
    item = StockItem.objects.get(part_type=part)
    stock.set_quantity(item, 3)

    undo(last_event())

    item.refresh_from_db()
    assert item.quantity == 10
    verify_clean()


def test_undo_move_into_a_new_lot_puts_the_stock_back() -> None:
    part = stocked(10)
    source = StockItem.objects.get(part_type=part)
    dest = make_location()
    stock.move(source, dest, 4)

    undo(last_event())

    source.refresh_from_db()
    assert source.quantity == 10
    assert StockItem.objects.filter(part_type=part).count() == 1
    assert counters(part) == (10, 0)
    verify_clean()


def test_undo_survives_an_unrelated_later_adjustment_of_the_same_item() -> None:
    part = stocked(10)
    item = StockItem.objects.get(part_type=part)
    stock.adjust(item, -4)
    event = last_event()
    stock.adjust(item, 20)  # 26 now

    undo(event)

    item.refresh_from_db()
    assert item.quantity == 30  # 26 + the 4 taken by the undone event
    assert counters(part) == (30, 0)
    verify_clean()


def test_undo_conflicts_when_a_later_change_used_the_stock_up_and_writes_nothing() -> (
    None
):
    part = stocked(10)
    item = StockItem.objects.get(part_type=part)
    stock.adjust(item, 5)  # 15
    event = last_event()
    stock.adjust(item, -12)  # 3: reverting the +5 would need -2
    events_before = event_count()

    with pytest.raises(UndoConflict):
        undo(event)

    item.refresh_from_db()
    assert item.quantity == 3
    assert counters(part) == (3, 0)
    assert event_count() == events_before
    event.refresh_from_db()
    assert event.undone_at is None
    verify_clean()


def test_undo_receive_conflicts_when_the_lot_was_changed_later() -> None:
    part = stocked(5)
    item = stock.receive(part, make_location(), 7)
    event = last_event()
    stock.adjust(item, 1)

    with pytest.raises(UndoConflict) as caught:
        undo(event)

    assert any("StockItem" in c for c in caught.value.conflicts)
    assert StockItem.objects.filter(pk=item.pk).exists()
    verify_clean()


def test_undo_receive_conflicts_when_the_stock_is_now_reserved() -> None:
    part = stocked(5)
    stock.receive(part, make_location(), 5)
    event = last_event()
    planned((part, 10))
    reservations.reserve(Project.objects.get(), part, 10)

    with pytest.raises(UndoConflict):  # on_hand 10 -> 5 would drop below reserved 10
        undo(event)

    assert counters(part) == (10, 10)
    verify_clean()


# --- reservations and projects -------------------------------------------------------


def test_undo_reserve_and_release() -> None:
    part = stocked(10)
    project = planned((part, 8))
    reservations.reserve(project, part, 6)
    reserve_event = last_event()
    assert counters(part) == (10, 6)

    undo(reserve_event)
    assert counters(part) == (10, 0)
    assert ProjectLine.objects.get().reserved == 0
    verify_clean()

    reservations.reserve(project, part, 6)
    reservations.release(project, part, 4)
    release_event = last_event()
    assert counters(part) == (10, 2)

    undo(release_event)
    assert counters(part) == (10, 6)
    assert ProjectLine.objects.get().reserved == 6
    verify_clean()


def test_undo_project_done_restores_stock_holds_and_status() -> None:
    part = stocked(3, 7)
    project = planned((part, 6), name="Robot", status=Project.Status.ACTIVE)
    reservations.reserve(project, part, 4)
    project_service.set_status(project, Project.Status.DONE)
    done_event = last_event()
    assert counters(part) == (4, 0)
    assert Consumption.objects.exists()

    undo(done_event)

    project.refresh_from_db()
    line = ProjectLine.objects.get()
    assert (project.status, project.completed_at) == (Project.Status.ACTIVE, None)
    assert (line.reserved, line.consumed) == (4, 0)
    assert not Consumption.objects.exists()
    assert sorted(StockItem.objects.values_list("quantity", flat=True)) == [3, 7]
    assert counters(part) == (10, 4)
    verify_clean()


def test_undo_project_done_when_everything_was_reserved() -> None:
    part = stocked(10)
    project = planned((part, 10))
    reservations.reserve(project, part, 10)  # on_hand == reserved
    project_service.set_status(project, Project.Status.DONE)

    undo(last_event())

    assert counters(part) == (10, 10)
    assert Project.objects.get().status == Project.Status.PLANNED
    verify_clean()


def test_undo_project_cancel_restores_the_holds() -> None:
    part = stocked(10)
    project = planned((part, 8))
    reservations.reserve(project, part, 5)
    project_service.set_status(project, Project.Status.CANCELLED)
    assert counters(part) == (10, 0)

    undo(last_event())

    assert counters(part) == (10, 5)
    assert Project.objects.get().status == Project.Status.PLANNED
    assert ProjectLine.objects.get().reserved == 5
    verify_clean()


def test_undo_project_done_survives_a_later_receive_of_the_same_part() -> None:
    part = stocked(5)
    project = planned((part, 5))
    project_service.set_status(project, Project.Status.DONE)
    event = last_event()
    stock.receive(part, make_location(), 2)

    undo(event)

    assert counters(part) == (7, 0)
    verify_clean()


def test_undo_remove_line_is_refused_when_the_project_was_cancelled_meanwhile() -> None:
    """The recreated line would hold stock for a cancelled project: counter drift."""
    part = stocked(10)
    project = planned((part, 6))
    reservations.reserve(project, part, 6)
    project_service.remove_line(project, part)
    remove_event = last_event()
    project_service.set_status(project, Project.Status.CANCELLED)

    with pytest.raises(UndoConflict):
        undo(remove_event)

    assert not ProjectLine.objects.exists()
    verify_clean()


def test_undo_remove_line_is_refused_when_the_part_became_a_tool() -> None:
    """The recreated line would put a tool on an open bill of materials."""
    part = make_part()
    project = planned((part, 1))
    project_service.remove_line(project, part)
    remove_event = last_event()
    catalog.update_part_type(part, is_tool=True)

    with pytest.raises(UndoConflict, match="open project"):
        undo(remove_event)

    assert not ProjectLine.objects.exists()


def test_undo_cancel_is_refused_even_when_the_tool_already_breaks_another_rule() -> (
    None
):
    part = make_part(tracked_individually=True)
    project = planned((part, 1))
    project_service.set_status(project, Project.Status.CANCELLED)
    cancel_event = last_event()
    catalog.update_part_type(part, is_tool=True)
    make_stock(part, quantity=2, is_instance=True)  # one row, two tools
    PartType.objects.filter(pk=part.pk).update(on_hand=2)

    with pytest.raises(UndoConflict, match="open project"):
        undo(cancel_event)


def test_undo_set_line_after_a_later_edit_is_a_conflict_not_a_sum() -> None:
    part = stocked(20)
    project = planned((part, 10))
    project_service.set_line(project, part, 5)
    event = last_event()
    project_service.set_line(project, part, 8)

    with pytest.raises(UndoConflict):
        undo(event)

    assert ProjectLine.objects.get().quantity == 8


def test_undo_set_line_restores_the_quantity_when_nothing_changed_since() -> None:
    part = stocked(20)
    project = planned((part, 10))
    project_service.set_line(project, part, 5)

    undo(last_event())

    assert ProjectLine.objects.get().quantity == 10


def test_undo_project_create_with_only_its_own_lines_deletes_them() -> None:
    part = stocked(10)
    planned((part, 4))

    undo(last_event())

    assert not Project.objects.exists()
    assert not ProjectLine.objects.exists()
    verify_clean()


def test_undo_project_create_after_lines_were_added_later_deletes_nothing() -> None:
    part, other = stocked(10), stocked(10)
    project = planned((part, 4))
    create_event = last_event()
    project_service.set_line(project, other, 2)

    with pytest.raises(UndoConflict) as caught:
        undo(create_event)

    assert any("ProjectLine" in c for c in caught.value.conflicts)
    assert Project.objects.count() == 1
    assert ProjectLine.objects.count() == 2


def test_undo_remove_line_recreates_it_with_its_hold() -> None:
    part = stocked(10)
    project = planned((part, 6))
    reservations.reserve(project, part, 4)
    project_service.remove_line(project, part)
    assert counters(part) == (10, 0)

    undo(last_event())

    line = ProjectLine.objects.get()
    assert (line.quantity, line.reserved) == (6, 4)
    assert counters(part) == (10, 4)
    verify_clean()


# --- catalog and locations -----------------------------------------------------------


def test_undo_catalog_create_update_delete() -> None:
    cat = catalog.create_category("Fasteners")
    undo(last_event())
    assert not Category.objects.exists()

    undo(AuditEvent.objects.filter(undoes__isnull=False).get())  # redo the create
    assert Category.objects.get(pk=cat.pk).name == "Fasteners"

    catalog.update_category(cat, name="Screws")
    undo(last_event())
    assert Category.objects.get(pk=cat.pk).name == "Fasteners"

    catalog.delete_category(cat)
    assert not Category.objects.exists()
    undo(last_event())
    assert Category.objects.get(pk=cat.pk).name == "Fasteners"


def test_undo_delete_part_type_recreates_the_row_with_its_pk_and_code() -> None:
    part = make_part()
    catalog.delete_part_type(part)

    undo(last_event())

    restored = PartType.objects.get(pk=part.pk)
    assert (restored.name, restored.code) == (part.name, part.code)
    verify_clean()


def test_undo_category_create_cannot_cascade_away_later_work() -> None:
    cat = catalog.create_category("Fasteners")
    create_event = last_event()
    part = catalog.create_part_type(cat, "M3 screw", "count", {})

    with pytest.raises(UndoConflict):
        undo(create_event)

    assert Category.objects.filter(pk=cat.pk).exists()
    assert PartType.objects.filter(pk=part.pk).exists()


def test_undo_category_create_removes_its_attribute_definitions_from_the_same_event() -> (
    None
):
    cat = catalog.create_category("Fasteners")
    undo(last_event())
    assert not Category.objects.filter(pk=cat.pk).exists()


def test_undo_location_create_is_refused_once_stock_lives_there() -> None:
    loc = locations.create_location("Shelf")
    create_event = last_event()
    stock.receive(make_part(), loc, 3)

    with pytest.raises(UndoConflict):
        undo(create_event)

    assert Location.objects.filter(pk=loc.pk).exists()


def test_undo_location_rename_move_and_delete() -> None:
    root_a = locations.create_location("A")
    root_b = locations.create_location("B")
    child = locations.create_location("Bin", root_a)
    grandchild = locations.create_location("Slot", child)
    paths = {loc.pk: loc.path for loc in (root_a, child, grandchild)}

    locations.move_location(child, root_b)
    assert Location.objects.get(pk=grandchild.pk).path.startswith(root_b.path)
    undo(last_event())
    assert {loc.pk: loc.path for loc in Location.objects.filter(pk__in=paths)} == paths
    assert Location.objects.get(pk=child.pk).parent_id == root_a.pk

    locations.rename_location(root_a, "Renamed")
    undo(last_event())
    assert Location.objects.get(pk=root_a.pk).name == "A"

    locations.delete_location(grandchild)
    undo(last_event())
    assert Location.objects.get(pk=grandchild.pk).path == paths[grandchild.pk]


def test_undo_location_delete_conflicts_when_the_name_is_taken_again() -> None:
    loc = locations.create_location("Shelf")
    locations.delete_location(loc)
    delete_event = last_event()
    locations.create_location("Shelf")

    with pytest.raises(UndoConflict):
        undo(delete_event)

    assert Location.objects.filter(name="Shelf").count() == 1


def test_undo_location_move_is_refused_when_a_later_child_would_go_stale() -> None:
    a = locations.create_location("A")
    b = locations.create_location("B")
    locations.move_location(a, b)
    move_event = last_event()
    child = locations.create_location("Child", a)

    with pytest.raises(UndoConflict):
        undo(move_event)

    child.refresh_from_db()
    assert child.path == f"/{b.pk}/{a.pk}/{child.pk}/"


def test_undo_of_an_older_location_move_cannot_create_a_parent_cycle() -> None:
    b = locations.create_location("B")
    a = locations.create_location("A", b)
    locations.move_location(a, None)
    first_move = last_event()
    locations.move_location(b, a)

    with pytest.raises(UndoConflict):
        undo(first_move)

    assert Location.objects.get(pk=a.pk).parent_id is None


@pytest.mark.parametrize(
    "change", [{"unit": "g"}, {"tracked_individually": True}], ids=["unit", "tracking"]
)
def test_undo_cannot_revert_a_locked_part_field_once_stock_exists(change) -> None:
    part = make_part()
    catalog.update_part_type(part, **change)
    change_event = last_event()
    stock.receive(PartType.objects.get(pk=part.pk), make_location(), 500)

    with pytest.raises(UndoConflict):
        undo(change_event)

    part.refresh_from_db()
    assert all(getattr(part, name) == value for name, value in change.items())


@pytest.mark.parametrize(
    ("before", "after", "value"),
    [
        ({"type": "text"}, {"type": "integer"}, "240"),
        (
            {"type": "choice", "choices": ["red"]},
            {"choices": ["red", "blue"]},
            "blue",
        ),
    ],
    ids=["type", "choice"],
)
def test_undo_of_an_attribute_change_cannot_invalidate_stored_values(
    before, after, value
) -> None:
    cat = make_category()
    defn = catalog.add_attribute(cat, "a", "A", **before)
    catalog.update_attribute(defn, **after)
    change_event = last_event()
    catalog.create_part_type(cat, "P", "count", {"a": value})

    with pytest.raises(UndoConflict):
        undo(change_event)


def test_undo_is_not_blocked_by_an_invalid_value_it_did_not_introduce() -> None:
    cat = make_category()
    defn = catalog.add_attribute(cat, "a", "A", "choice", choices=["red", "green"])
    part = catalog.create_part_type(cat, "P", "count", {"a": "red"})
    catalog.update_attribute(defn, choices=["red"])
    change_event = last_event()
    PartType.objects.filter(pk=part.pk).update(attributes={"a": "blue"})  # old data

    undo(change_event)

    defn.refresh_from_db()
    assert defn.choices == ["red", "green"]


def test_undo_is_not_blocked_by_a_stale_path_elsewhere_in_the_tree() -> None:
    stale = locations.create_location("Stale")
    Location.objects.filter(pk=stale.pk).update(path="/999/")  # old data
    loc = locations.create_location("Shelf")
    locations.rename_location(loc, "Renamed")

    undo(last_event())

    assert Location.objects.get(pk=loc.pk).name == "Shelf"


def test_undo_of_a_part_edit_cannot_restore_a_removed_choice() -> None:
    cat = make_category()
    defn = catalog.add_attribute(cat, "a", "A", "choice", choices=["red", "blue"])
    part = catalog.create_part_type(cat, "P", "count", {"a": "blue"})
    catalog.update_part_type(part, attributes={})
    clear_event = last_event()
    catalog.update_attribute(defn, choices=["red"])

    with pytest.raises(UndoConflict):
        undo(clear_event)

    part.refresh_from_db()
    assert part.attributes == {}


# --- photos --------------------------------------------------------------------------


def test_undo_photo_remove_restores_the_photo_with_files_untouched() -> None:
    part = make_part()
    first, second = two_photos(part)
    names = [first.file.name, first.thumb.name]
    photo_service.remove_photo(first)  # first was primary: second is promoted
    assert live_primary(part) == [second.pk]

    undo(last_event())

    first.refresh_from_db()
    assert first.removed_at is None
    assert live_primary(part) == [first.pk]
    assert all(default_storage.exists(n) for n in names)


def test_undo_photo_set_primary_never_has_two_live_primaries() -> None:
    part = make_part()
    first, second = two_photos(part)
    photo_service.set_primary(second)
    assert live_primary(part) == [second.pk]

    undo(last_event())

    assert live_primary(part) == [first.pk]


def test_undo_photo_reorder() -> None:
    part = make_part()
    first, second = two_photos(part)
    photo_service.reorder(part, [second.pk, first.pk])

    undo(last_event())

    assert list(
        PartPhoto.objects.filter(part_type=part).values_list("pk", flat=True)
    ) == [first.pk, second.pk]


def test_undo_photo_add_then_redo_with_a_missing_file_is_a_conflict() -> None:
    part = make_part()
    photo = photo_service.add_photo(part, photo_upload(1))
    undo(last_event())
    assert not PartPhoto.objects.exists()
    undo_event = last_event()
    default_storage.delete(photo.thumb.name)

    with pytest.raises(UndoConflict) as caught:
        undo(undo_event)  # redo would re-create a row whose thumb is gone

    assert any("file missing" in c for c in caught.value.conflicts)
    assert not PartPhoto.objects.exists()


def test_undo_photo_add_then_redo_restores_the_row_while_files_exist() -> None:
    part = make_part()
    photo = photo_service.add_photo(part, photo_upload(1))
    undo(last_event())

    undo(last_event())

    restored = PartPhoto.objects.get(pk=photo.pk)
    assert restored.file.name == photo.file.name
    assert restored.is_primary


def test_undo_of_a_remove_conflicts_when_a_file_was_purged() -> None:
    part = make_part()
    first, _ = two_photos(part)
    photo_service.remove_photo(first)
    remove_event = last_event()
    default_storage.delete(first.file.name)

    with pytest.raises(UndoConflict):
        undo(remove_event)

    first.refresh_from_db()
    assert first.removed_at is not None


def test_undo_of_a_photo_remove_cannot_exceed_the_photo_limit(settings) -> None:
    settings.HOARDWARE_PHOTO_MAX_PER_PART = 2
    part = make_part()
    first, _ = two_photos(part)
    photo_service.remove_photo(first)
    remove_event = last_event()
    photo_service.add_photo(part, photo_upload(3))

    with pytest.raises(UndoConflict):
        undo(remove_event)

    first.refresh_from_db()
    assert first.removed_at is not None


# --- event bookkeeping ---------------------------------------------------------------


def test_undo_writes_an_undo_event_and_marks_the_original() -> None:
    part = stocked(10)
    stock.adjust(StockItem.objects.get(part_type=part), -4)
    event = last_event()

    result = undo(event)

    event.refresh_from_db()
    assert result.action == "undo"
    assert result.undoes_id == event.pk
    assert (event.undone_by_id, event.undone_at is not None) == (result.pk, True)
    assert AuditChange.objects.filter(
        event=result, model="inventory.StockItem"
    ).exists()
    assert AuditChange.objects.filter(event=result, model="inventory.PartType").exists()


def test_a_second_undo_of_the_same_event_is_refused() -> None:
    part = stocked(10)
    stock.adjust(StockItem.objects.get(part_type=part), -4)
    event = last_event()
    undo(event)
    events_before = event_count()

    with pytest.raises(AlreadyUndone):
        undo(event)

    assert counters(part) == (10, 0)
    assert event_count() == events_before


def test_undoing_the_undo_redoes_the_change() -> None:
    part = stocked(10)
    item = StockItem.objects.get(part_type=part)
    stock.adjust(item, -4)
    undo(last_event())
    assert counters(part) == (10, 0)

    redo = undo(last_event())

    item.refresh_from_db()
    assert item.quantity == 6
    assert counters(part) == (6, 0)
    assert redo.undoes.action == "undo"
    verify_clean()


def test_redo_of_project_done_consumes_again() -> None:
    part = stocked(10)
    project = planned((part, 6))
    reservations.reserve(project, part, 6)
    project_service.set_status(project, Project.Status.DONE)
    undo(last_event())

    undo(last_event())

    assert Project.objects.get().status == Project.Status.DONE
    assert counters(part) == (4, 0)
    assert Consumption.objects.filter(line__project=project).exists()
    verify_clean()


def test_a_read_only_actor_cannot_undo() -> None:
    part = stocked(10)
    stock.adjust(StockItem.objects.get(part_type=part), -4)
    event = last_event()
    events_before = event_count()

    with use_actor(READ_ONLY), pytest.raises(PermissionDenied):
        undo(event)

    assert counters(part) == (6, 0)
    assert event_count() == events_before


def test_undo_event_carries_the_acting_user() -> None:
    part = stocked(10)
    stock.adjust(StockItem.objects.get(part_type=part), -4)
    ctx = ActorContext(None, "maker", None, "", "web", False)

    with use_actor(ctx):
        result = undo(last_event())

    assert (result.username, result.source) == ("maker", "web")


def test_undo_conflict_lists_every_problem_row() -> None:
    cat = make_category()
    part = make_part(cat)
    catalog.update_part_type(part, name="Renamed", notes="x")
    event = last_event()
    catalog.update_part_type(part, name="Again", notes="y")

    with pytest.raises(UndoConflict) as caught:
        undo(event)

    assert "name" in caught.value.conflicts[0]
    assert "notes" in caught.value.conflicts[0]


# --- concurrency ---------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_simultaneous_undos_of_one_event_let_exactly_one_win() -> None:
    part = stocked(10)
    stock.adjust(StockItem.objects.get(part_type=part), -4)
    event = last_event()

    results, errors = run_together(lambda i: undo(event))

    assert len(results) == 1, (results, errors)
    assert all(isinstance(e, AlreadyUndone) for e in errors), errors
    assert counters(part) == (10, 0)
    assert AuditEvent.objects.filter(undoes=event).count() == 1
    verify_clean()


# --- fidelity and corrupt snapshots --------------------------------------------------


def crafted_event(model: str, object_id: int, op: str, **changes) -> AuditEvent:
    event = AuditEvent.objects.create(action="crafted", source="system")
    AuditChange.objects.create(
        event=event, seq=0, model=model, object_id=str(object_id), op=op, **changes
    )
    return event


def assert_refused_without_trace(event: AuditEvent) -> UndoConflict:
    events_before = event_count()
    with pytest.raises(UndoConflict) as caught:
        undo(event)
    assert event_count() == events_before
    event.refresh_from_db()
    assert event.undone_at is None
    return caught.value


def test_undo_delete_restores_the_recorded_created_at() -> None:
    part = make_part()
    original = PartType.objects.get(pk=part.pk).created_at
    catalog.delete_part_type(part)

    undo(last_event())

    assert PartType.objects.get(pk=part.pk).created_at == original


def test_undo_delete_with_a_non_numeric_value_is_a_conflict() -> None:
    before = snapshot(make_part()) | {"id": 9001, "code": "PCRAFTED1", "on_hand": "abc"}
    event = crafted_event("inventory.PartType", 9001, "delete", before=before)

    assert_refused_without_trace(event)

    assert not PartType.objects.filter(pk=9001).exists()


def test_undo_update_with_a_non_numeric_value_is_a_conflict() -> None:
    part = make_part()
    counter = crafted_event(
        "inventory.PartType",
        part.pk,
        "update",
        before={"on_hand": "abc"},
        after={"on_hand": 0},
    )
    plain = crafted_event(
        "inventory.PartType",
        part.pk,
        "update",
        before={"min_stock": "abc"},
        after={"min_stock": None},
    )

    assert_refused_without_trace(counter)
    assert_refused_without_trace(plain)


def test_undo_delete_with_a_path_traversal_file_name_is_a_conflict() -> None:
    photo = photo_service.add_photo(make_part(), photo_upload(1))
    before = snapshot(photo) | {"id": 9002, "file": "../../etc/passwd"}
    event = crafted_event("inventory.PartPhoto", 9002, "delete", before=before)

    error = assert_refused_without_trace(event)

    assert any("file missing" in c for c in error.conflicts)
    assert not PartPhoto.objects.filter(pk=9002).exists()


def test_undo_delete_whose_foreign_key_parent_is_gone_is_a_conflict() -> None:
    item = stock.receive(make_part(), make_location(), 1)
    before = snapshot(item) | {"id": 9003, "code": "ICRAFTED1", "part_type_id": 424242}
    event = crafted_event("inventory.StockItem", 9003, "delete", before=before)

    assert_refused_without_trace(event)

    assert not StockItem.objects.filter(pk=9003).exists()
