import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from audit.context import ActorContext, use_actor
from audit.models import AuditChange, AuditEvent
from inventory.models import Location
from inventory.services import catalog, locations
from inventory.tests.factories import make_location, make_part, make_stock

pytestmark = pytest.mark.django_db

READ_ONLY = ActorContext(None, "viewer", None, "", "web", True)


def tree() -> tuple[Location, Location, Location, Location]:
    root = locations.create_location("Shop")
    shelf = locations.create_location("Shelf", root)
    bin_ = locations.create_location("Bin", shelf)
    other = locations.create_location("Garage")
    return root, shelf, bin_, other


def test_create_and_rename_write_one_event_each() -> None:
    root = locations.create_location("Shop")
    child = locations.create_location("Shelf", root)
    locations.rename_location(child, "Rack")
    assert list(AuditEvent.objects.order_by("id").values_list("action", flat=True)) == [
        "location.create",
        "location.create",
        "location.rename",
    ]
    child.refresh_from_db()
    assert (child.name, child.path) == ("Rack", f"{root.path}{child.pk}/")
    with pytest.raises(ValidationError):
        locations.create_location("Rack", root)  # sibling name taken


def test_move_rewrites_subtree_paths_in_one_audited_event() -> None:
    root, shelf, bin_, other = tree()
    outside = make_location("Outside")
    AuditEvent.objects.all().delete()

    locations.move_location(shelf, other)

    for loc in (root, shelf, bin_, other, outside):
        loc.refresh_from_db()
    assert shelf.parent_id == other.pk
    assert shelf.path == f"{other.path}{shelf.pk}/"
    assert bin_.path == f"{shelf.path}{bin_.pk}/"
    assert root.path == f"/{root.pk}/"
    assert outside.path == f"/{outside.pk}/"

    (event,) = AuditEvent.objects.all()
    assert event.action == "location.move"
    changed = {c.object_id for c in event.changes.filter(op=AuditChange.Op.UPDATE)}
    assert changed == {str(shelf.pk), str(bin_.pk)}


def test_move_to_root_and_prefix_lookalike_ids() -> None:
    _, shelf, bin_, _ = tree()
    locations.move_location(shelf, None)
    shelf.refresh_from_db()
    bin_.refresh_from_db()
    assert shelf.parent_id is None
    assert shelf.path == f"/{shelf.pk}/"
    assert bin_.path == f"/{shelf.pk}/{bin_.pk}/"


def test_move_into_own_subtree_refused() -> None:
    root, shelf, bin_, _ = tree()
    n = AuditEvent.objects.count()
    for target in (shelf, bin_):
        with pytest.raises(catalog.InvalidMove):
            locations.move_location(shelf, target)
    root.refresh_from_db()
    shelf.refresh_from_db()
    assert shelf.parent_id == root.pk
    assert AuditEvent.objects.count() == n


def test_move_onto_same_named_sibling_refused_and_rolled_back() -> None:
    root, shelf, bin_, other = tree()
    locations.create_location("Shelf", other)
    with pytest.raises(ValidationError):
        locations.move_location(shelf, other)
    shelf.refresh_from_db()
    bin_.refresh_from_db()
    assert shelf.parent_id == root.pk
    assert bin_.path == f"{shelf.path}{bin_.pk}/"


def test_delete_refused_with_children_or_stock() -> None:
    root, shelf, bin_, _ = tree()
    with pytest.raises(catalog.InUse):
        locations.delete_location(root)
    make_stock(make_part(), bin_, quantity=0)
    with pytest.raises(catalog.InUse):
        locations.delete_location(bin_)
    empty = locations.create_location("Empty")
    locations.delete_location(empty)
    assert not Location.objects.filter(pk=empty.pk).exists()
    assert Location.objects.filter(pk=bin_.pk).exists()


def test_ensure_path_is_idempotent() -> None:
    before = Location.objects.count()
    first = locations.ensure_path(["Shop", "Shelf", "Bin"])
    count = Location.objects.count()
    events = AuditEvent.objects.count()
    again = locations.ensure_path(["Shop", "Shelf", "Bin"])
    assert again.pk == first.pk
    assert Location.objects.count() == count == before + 3
    assert AuditEvent.objects.count() == events  # nothing changed, nothing audited
    sibling = locations.ensure_path(["Shop", "Shelf", "Tray"])
    assert sibling.parent_id == first.parent_id
    with pytest.raises(ValueError, match="at least one"):
        locations.ensure_path([])


def test_read_only_actor_refused_by_every_function() -> None:
    root, shelf, _, _ = tree()
    n = AuditEvent.objects.count()
    rows = Location.objects.count()
    calls = [
        lambda: locations.create_location("x"),
        lambda: locations.rename_location(shelf, "y"),
        lambda: locations.move_location(shelf, None),
        lambda: locations.delete_location(shelf),
        lambda: locations.ensure_path(["a", "b"]),
    ]
    with use_actor(READ_ONLY):
        for call in calls:
            with pytest.raises(PermissionDenied):
                call()
    assert AuditEvent.objects.count() == n
    root.refresh_from_db()
    assert Location.objects.count() == rows


def deep_chain(depth: int) -> Location:
    loc = None
    for i in range(depth):
        loc = locations.create_location(f"d{i}", loc)
    return loc


def test_depth_guard_on_create_ensure_path_and_move() -> None:
    leaf = deep_chain(1)
    while len(leaf.path) + 21 <= 255:
        leaf = locations.create_location("n", leaf)
    before = Location.objects.count()
    with pytest.raises(catalog.InvalidMove):
        locations.create_location("too deep", leaf)
    with pytest.raises(catalog.InvalidMove):
        locations.ensure_path(["a", "b"] + ["c"] * 120)
    assert Location.objects.count() == before  # the whole call rolled back

    # moving a subtree under the deep leaf would overflow the path
    shallow = locations.create_location("top")
    kid = shallow
    for _ in range(15):
        kid = locations.create_location("kid", kid)
    with pytest.raises(catalog.InvalidMove):
        locations.move_location(shallow, leaf)
    shallow.refresh_from_db()
    assert shallow.parent_id is None


def test_move_onto_same_named_root_refused() -> None:
    root = locations.create_location("Shop")
    child = locations.create_location("Garage", root)
    locations.create_location("Garage")
    with pytest.raises(ValidationError):
        locations.move_location(child, None)
    child.refresh_from_db()
    assert child.parent_id == root.pk
