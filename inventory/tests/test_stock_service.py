import random
from io import StringIO

import pytest
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction

from audit.context import ActorContext, use_actor
from audit.models import AuditEvent
from audit.recorder import audit_action
from audit.undo import UndoConflict, undo
from inventory.models import Location, PartType, StockItem
from inventory.services import catalog, stock
from inventory.services.stock import InsufficientStock, ReservedStock, StockError
from inventory.tests.factories import make_location, make_part, make_stock
from inventory.units import MAX_QUANTITY, MAX_TOTAL
from projects.models import Project, ProjectLine

pytestmark = pytest.mark.django_db


def hold(part: PartType, quantity: int, name: str = "Robot", **project) -> ProjectLine:
    """A consistent hold: a project line plus the cached part counter."""
    project = Project.objects.create(name=name, **project)
    line = ProjectLine.objects.create(
        project=project, part_type=part, quantity=quantity, reserved=quantity
    )
    PartType.objects.filter(pk=part.pk).update(reserved=quantity)
    return line


def refreshed(obj):
    obj.refresh_from_db()
    return obj


def verify() -> str:
    out = StringIO()
    call_command("verify_stock", stdout=out)
    return out.getvalue()


def only_event() -> AuditEvent:
    (event,) = AuditEvent.objects.all()
    return event


def changes_by_model(event: AuditEvent) -> dict:
    return {c.model: c for c in event.changes.all()}


def test_receive_merges_bulk_lots_per_location() -> None:
    part, here, there = make_part(), make_location(), make_location()

    first = stock.receive(part, here, 5)
    second = stock.receive(part, here, 3)
    elsewhere = stock.receive(part, there, 2)

    assert first.pk == second.pk
    assert second.quantity == 8
    assert elsewhere.pk != first.pk
    assert StockItem.objects.filter(part_type=part).count() == 2
    assert refreshed(part).on_hand == 10
    verify()


def test_receive_creates_separate_instances_for_tracked_parts() -> None:
    spool = make_part(tracked_individually=True, unit="g")
    here = make_location()

    a = stock.receive(spool, here, 1000, initial_quantity=1000, label="red")
    b = stock.receive(spool, here, 400, initial_quantity=1000, label="blue")

    assert a.pk != b.pk
    assert (a.is_instance, a.initial_quantity, a.label) == (True, 1000, "red")
    assert (b.quantity, b.label) == (400, "blue")
    assert refreshed(spool).on_hand == 1400
    verify()


@pytest.mark.parametrize("quantity", [0, -1, True, 1.5, MAX_QUANTITY + 1])
def test_receive_rejects_invalid_quantity(quantity) -> None:
    part = make_part()

    with pytest.raises(StockError):
        stock.receive(part, make_location(), quantity)

    assert not StockItem.objects.exists()
    assert not AuditEvent.objects.exists()


def test_initial_quantity_is_refused_for_bulk_parts() -> None:
    with pytest.raises(StockError):
        stock.receive(make_part(), make_location(), 1, initial_quantity=1)


def test_receive_over_max_quantity_into_one_lot_is_refused() -> None:
    part, here = make_part(), make_location()
    stock.receive(part, here, MAX_QUANTITY)

    with pytest.raises(StockError):
        stock.receive(part, here, 1)

    (lot,) = StockItem.objects.all()
    assert lot.quantity == MAX_QUANTITY
    assert refreshed(part).on_hand == MAX_QUANTITY
    verify()


def bottled() -> PartType:
    return make_part(
        tracked_individually=True, unit="ml", container="bottle", container_size=500
    )


def test_receiving_containers_is_one_event_that_undoes_them_all() -> None:
    part = bottled()
    items = stock.receive_containers(part, make_location(), 2)

    assert [(i.quantity, i.initial_quantity) for i in items] == [(500, 500)] * 2
    undo(only_event())
    assert not StockItem.objects.exists()
    assert refreshed(part).on_hand == 0


def test_a_received_container_is_full_size_unless_opted_out() -> None:
    part, here = bottled(), make_location()

    assert stock.receive(part, here, 200).initial_quantity == 500
    with pytest.raises(StockError):
        stock.receive(part, here, 501)
    loose = stock.receive(part, here, 501, use_container_size=False)
    assert loose.initial_quantity is None


def test_undo_cannot_untrack_a_part_that_has_a_container_size() -> None:
    part = make_part()
    catalog.update_part_type(part, tracked_individually=True)
    tracked = AuditEvent.objects.get()
    catalog.update_part_type(part, container_size=500)

    with pytest.raises(UndoConflict):
        undo(tracked)
    assert refreshed(part).tracked_individually


def test_a_container_never_holds_more_than_a_full_one_also_through_undo() -> None:
    item = stock.receive(bottled(), make_location(), 500)
    stock.adjust(item, -200)
    used = AuditEvent.objects.latest("id")

    with pytest.raises(StockError):
        stock.adjust(item, 201)
    with pytest.raises(StockError):
        stock.set_quantity(item, 501)
    stock.set_quantity(item, 500)
    with pytest.raises(UndoConflict):
        undo(used)  # would add the 200 again
    assert refreshed(item).quantity == 500


def test_receive_over_max_total_is_refused() -> None:
    part = make_part()
    PartType.objects.filter(pk=part.pk).update(on_hand=MAX_TOTAL)

    with pytest.raises(StockError):
        stock.receive(part, make_location(), 1)

    assert not StockItem.objects.exists()
    assert refreshed(part).on_hand == MAX_TOTAL


def test_adjust_below_zero_is_refused() -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 5)
    AuditEvent.objects.all().delete()

    with pytest.raises(InsufficientStock):
        stock.adjust(item, -6)

    assert refreshed(item).quantity == 5
    assert refreshed(part).on_hand == 5
    assert not AuditEvent.objects.exists()


def test_adjust_zero_is_refused() -> None:
    item = stock.receive(make_part(), make_location(), 5)

    with pytest.raises(StockError):
        stock.adjust(item, 0)


def test_adjust_cannot_dip_into_reserved_stock_and_names_holders() -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 10)
    hold(part, 8, name="Quadcopter", status="active")
    AuditEvent.objects.all().delete()

    with pytest.raises(ReservedStock, match="Quadcopter"):
        stock.adjust(item, -3)

    assert refreshed(item).quantity == 10
    assert refreshed(part).on_hand == 10
    assert not AuditEvent.objects.exists()
    stock.adjust(item, -2)  # exactly the available amount is fine
    assert refreshed(part).on_hand == 8
    verify()


def test_holds_of_finished_projects_do_not_block_removal() -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 10)
    ProjectLine.objects.create(
        project=Project.objects.create(name="Old", status="cancelled"),
        part_type=part,
        quantity=10,
    )

    stock.adjust(item, -10)

    assert refreshed(item).quantity == 0
    verify()


def test_set_quantity_applies_the_difference() -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 5)

    assert stock.set_quantity(item, 9).quantity == 9
    assert refreshed(part).on_hand == 9
    assert stock.set_quantity(item, 0).quantity == 0
    assert refreshed(part).on_hand == 0
    verify()


def test_set_quantity_to_current_value_records_nothing() -> None:
    item = stock.receive(make_part(), make_location(), 5)
    AuditEvent.objects.all().delete()

    stock.set_quantity(item, 5)

    assert not AuditEvent.objects.exists()


def test_set_quantity_cannot_go_below_reserved() -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 10)
    hold(part, 6)

    with pytest.raises(ReservedStock):
        stock.set_quantity(item, 5)

    assert refreshed(item).quantity == 10


def test_stale_item_does_not_cause_a_lost_update() -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 5)
    stock.adjust(item, 2)  # `item` still says 5

    stock.adjust(item, 1)

    assert refreshed(item).quantity == 8
    assert refreshed(part).on_hand == 8


def test_move_partial_lot_merges_into_destination_and_keeps_on_hand() -> None:
    part, src, dst = make_part(), make_location(), make_location()
    source = stock.receive(part, src, 10)
    destination = stock.receive(part, dst, 4)

    moved = stock.move(source, dst, 3)

    assert moved.pk == destination.pk
    assert moved.quantity == 7
    assert refreshed(source).quantity == 7
    assert refreshed(part).on_hand == 14
    verify()


def test_move_creates_destination_lot_and_leaves_the_remainder() -> None:
    part, src, dst = make_part(), make_location(), make_location()
    source = stock.receive(part, src, 10)

    moved = stock.move(source, dst)

    assert moved.pk != source.pk
    assert (refreshed(source).quantity, moved.quantity) == (0, 10)
    assert refreshed(part).on_hand == 10
    verify()


def test_move_more_than_the_lot_holds_is_refused() -> None:
    source = stock.receive(make_part(), make_location(), 3)

    with pytest.raises(InsufficientStock):
        stock.move(source, make_location(), 4)

    assert StockItem.objects.count() == 1


def test_move_instance_moves_whole_row() -> None:
    spool = make_part(tracked_individually=True)
    item = stock.receive(spool, make_location(), 7)
    dst = make_location()

    moved = stock.move(item, dst)

    assert moved.pk == item.pk
    assert refreshed(item).location_id == dst.pk
    assert StockItem.objects.count() == 1
    with pytest.raises(StockError):
        stock.move(item, make_location(), 3)
    verify()


def test_available_reads_current_counters() -> None:
    part = make_part()
    stock.receive(part, make_location(), 10)
    hold(part, 4)

    assert stock.available(part) == 6  # `part` instance is stale; the database is not


def test_receive_records_one_event_with_before_and_after() -> None:
    part, here = make_part(), make_location()
    lot = stock.receive(part, here, 5)
    AuditEvent.objects.all().delete()

    stock.receive(part, here, 3)

    event = only_event()
    changes = changes_by_model(event)
    assert event.action == "stock.receive"
    assert changes["inventory.StockItem"].before == {"quantity": 5}
    assert changes["inventory.StockItem"].after == {"quantity": 8}
    assert changes["inventory.PartType"].before == {"on_hand": 5}
    assert changes["inventory.PartType"].after == {"on_hand": 8}
    assert changes["inventory.StockItem"].object_id == str(lot.pk)


def test_first_receive_records_creation_of_the_lot() -> None:
    stock.receive(make_part(), make_location(), 5)

    changes = changes_by_model(only_event())
    assert changes["inventory.StockItem"].op == "create"
    assert changes["inventory.StockItem"].after["quantity"] == 5
    assert changes["inventory.PartType"].after == {"on_hand": 5}


def test_adjust_and_set_quantity_record_one_adjust_event_each() -> None:
    item = stock.receive(make_part(), make_location(), 5)
    AuditEvent.objects.all().delete()

    stock.adjust(item, -2, reason="broke one")
    stock.set_quantity(item, 10)

    first, second = AuditEvent.objects.order_by("id")
    assert (first.action, second.action) == ("stock.adjust", "stock.adjust")
    assert "broke one" in first.summary
    assert changes_by_model(first)["inventory.StockItem"].before == {"quantity": 5}
    assert changes_by_model(first)["inventory.StockItem"].after == {"quantity": 3}
    assert changes_by_model(second)["inventory.StockItem"].after == {"quantity": 10}
    assert changes_by_model(second)["inventory.PartType"].after == {"on_hand": 10}


def test_negative_adjustment_reads_as_use() -> None:
    item = stock.receive(make_part(name="Washer"), make_location(), 5)
    AuditEvent.objects.all().delete()

    stock.adjust(item, -2)

    assert only_event().summary == "Used 2 pcs of Washer"


def test_recount_reads_as_count() -> None:
    item = stock.receive(make_part(name="Washer"), make_location(), 5)
    AuditEvent.objects.all().delete()

    stock.set_quantity(item, 3)

    assert only_event().summary == "Counted 3 pcs of Washer"


def test_move_records_one_event_without_part_change() -> None:
    part, src, dst = make_part(), make_location(), make_location()
    source = stock.receive(part, src, 10)
    AuditEvent.objects.all().delete()

    moved = stock.move(source, dst, 4)

    event = only_event()
    changes = {c.object_id: c for c in event.changes.all()}
    assert event.action == "stock.move"
    assert changes[str(source.pk)].before == {"quantity": 10}
    assert changes[str(source.pk)].after == {"quantity": 6}
    assert changes[str(moved.pk)].op == "create"
    assert "inventory.PartType" not in {c.model for c in event.changes.all()}


@pytest.mark.parametrize(
    "call",
    [
        lambda item, part, loc: stock.receive(part, loc, 1),
        lambda item, part, loc: stock.adjust(item, 1),
        lambda item, part, loc: stock.set_quantity(item, 9),
        lambda item, part, loc: stock.move(item, loc),
    ],
)
def test_read_only_actor_cannot_change_stock(call) -> None:
    part, here, elsewhere = make_part(), make_location(), make_location()
    item = stock.receive(part, here, 5)
    AuditEvent.objects.all().delete()
    read_only = ActorContext(None, "viewer", 1, "ro", "mcp", True)

    with use_actor(read_only), pytest.raises(PermissionDenied):
        call(item, part, elsewhere)

    assert refreshed(item).quantity == 5
    assert (refreshed(item).location_id, refreshed(part).on_hand) == (here.pk, 5)
    assert not AuditEvent.objects.exists()


@pytest.mark.parametrize(
    "delta",
    [10**30, -(10**30), 2**63, -(2**63) - 1, MAX_QUANTITY + 1, -MAX_QUANTITY - 1],
)
def test_adjust_rejects_deltas_beyond_the_quantity_bound(delta) -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 5)
    AuditEvent.objects.all().delete()

    with pytest.raises(StockError):
        stock.adjust(item, delta)

    assert refreshed(item).quantity == 5
    assert refreshed(part).on_hand == 5
    assert not AuditEvent.objects.exists()


@pytest.mark.parametrize(
    "call",
    [
        lambda item, part, loc: stock.receive(part, loc, 0),
        lambda item, part, loc: stock.adjust(item, 0),
        lambda item, part, loc: stock.adjust(item, 10**30),
        lambda item, part, loc: stock.set_quantity(item, -1),
        lambda item, part, loc: stock.move(item, loc, 10**30),
        lambda item, part, loc: stock.move(item, item.location, 99),
    ],
)
def test_read_only_actor_gets_permission_denied_before_validation(call) -> None:
    part, here, elsewhere = make_part(), make_location(), make_location()
    item = stock.receive(part, here, 5)
    read_only = ActorContext(None, "viewer", 1, "ro", "mcp", True)

    with use_actor(read_only), pytest.raises(PermissionDenied):
        call(item, part, elsewhere)


def test_move_validates_quantity_even_to_the_same_location() -> None:
    here = make_location()
    lot = stock.receive(make_part(), here, 5)
    AuditEvent.objects.all().delete()

    with pytest.raises(InsufficientStock):
        stock.move(lot, here, 99)
    with pytest.raises(StockError):
        stock.move(lot, here, 0)

    assert refreshed(lot).quantity == 5
    assert not AuditEvent.objects.exists()


def test_receive_into_a_deleted_location_raises_does_not_exist() -> None:
    part, gone = make_part(), make_location()
    gone.delete()

    with pytest.raises(Location.DoesNotExist):
        stock.receive(part, gone, 1)

    assert not StockItem.objects.exists()
    assert refreshed(part).on_hand == 0


def test_refused_call_inside_an_outer_action_leaves_one_clean_event() -> None:
    part = make_part()
    item = stock.receive(part, make_location(), 10)
    hold(part, 8)
    AuditEvent.objects.all().delete()

    with transaction.atomic(), audit_action("test.batch"):
        with pytest.raises(ReservedStock):
            stock.adjust(item, -5)
        stock.adjust(item, -2)

    event = only_event()
    changes = changes_by_model(event)
    assert event.action == "test.batch"
    assert set(changes) == {"inventory.StockItem", "inventory.PartType"}
    assert changes["inventory.StockItem"].before == {"quantity": 10}
    assert changes["inventory.StockItem"].after == {"quantity": 8}
    assert changes["inventory.PartType"].before == {"on_hand": 10}
    assert changes["inventory.PartType"].after == {"on_hand": 8}
    verify()


def test_verify_stock_reports_drift_and_exits_nonzero() -> None:
    part = make_part(name="Resistor")
    make_stock(part, quantity=5)  # row written behind the service's back
    out = StringIO()

    with pytest.raises(CommandError):
        call_command("verify_stock", stdout=out)

    assert "Resistor" in out.getvalue()


def test_verify_stock_reports_reserved_drift() -> None:
    part = make_part(name="Capacitor")
    stock.receive(part, make_location(), 5)
    hold(part, 3)
    PartType.objects.filter(pk=part.pk).update(reserved=2)
    out = StringIO()

    with pytest.raises(CommandError):
        call_command("verify_stock", stdout=out)

    assert "Capacitor" in out.getvalue()


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_verify_stock_flags_holds_on_finished_projects(status) -> None:
    part = make_part()
    stock.receive(part, make_location(), 5)
    project = Project.objects.create(name="Gone", status=status)
    ProjectLine.objects.create(project=project, part_type=part, quantity=2, reserved=2)
    out = StringIO()

    with pytest.raises(CommandError):
        call_command("verify_stock", stdout=out)

    assert "Gone" in out.getvalue()


def test_random_operations_keep_counters_consistent() -> None:
    rng = random.Random(20260507)  # noqa: S311 (seeded, not security)
    parts = [
        make_part(),
        make_part(unit="g"),
        make_part(tracked_individually=True),
    ]
    locations = [make_location() for _ in range(3)]
    for part in parts:
        stock.receive(part, locations[0], 50)
    hold(parts[0], 20, name="A")
    hold(parts[2], 10, name="B", status="active")
    verify()

    succeeded = refused = 0
    for _ in range(200):
        items = list(StockItem.objects.all())
        part, item = rng.choice(parts), rng.choice(items)
        op = rng.choice(["receive", "adjust", "set", "move"])
        try:
            if op == "receive":
                stock.receive(part, rng.choice(locations), rng.randint(1, 30))
            elif op == "adjust":
                stock.adjust(item, rng.choice([-1, 1]) * rng.randint(1, 40))
            elif op == "set":
                stock.set_quantity(item, rng.randint(0, 60))
            else:
                stock.move(item, rng.choice(locations), rng.randint(1, 30))
            succeeded += 1
        except StockError:
            refused += 1

    assert succeeded > 20 and refused > 5  # both outcomes were actually exercised
    verify()


def test_serial_or_note_survives_a_second_receive_and_a_move() -> None:
    part = make_part()
    here, there = make_location(), make_location()
    stock.receive(part, here, 5)
    stock.receive(part, here, 5, label="batch 1")
    lot = stock.receive(part, here, 5, label="batch 2")
    assert lot.label == "batch 1; batch 2"

    moved = stock.move(lot, there)

    assert moved.label == "batch 1; batch 2"
    assert refreshed(lot).label == ""
    assert stock.move(moved, here, 5).label == "batch 1; batch 2"
    stock.set_quantity(refreshed(moved), 0)
    refilled = stock.receive(part, there, 1, label="batch 3")
    assert refilled.label == "batch 1; batch 2; batch 3"
