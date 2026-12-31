import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from audit.context import ActorContext, use_actor
from audit.models import AuditChange, AuditEvent
from audit.undo import UndoConflict, undo
from inventory.models import AttributeDefinition, PartType
from inventory.services import catalog
from inventory.tests.factories import (
    make_category,
    make_part,
    make_photo,
    make_stock,
)
from projects.models import Project, ProjectLine

pytestmark = pytest.mark.django_db

READ_ONLY = ActorContext(None, "viewer", None, "", "web", True)
Type = AttributeDefinition.Type


def events() -> list[str]:
    return list(AuditEvent.objects.order_by("id").values_list("action", flat=True))


def test_unit_is_locked_while_a_project_lists_the_part_also_for_undo(user) -> None:
    part = make_part()
    catalog.update_part_type(part, unit="g")
    changed = AuditEvent.objects.latest("id")
    line = ProjectLine.objects.create(
        project=Project.objects.create(name="Stand"), part_type=part, quantity=5000
    )

    with pytest.raises(catalog.LockedField):
        catalog.update_part_type(part, unit="m")
    actor = ActorContext(user.pk, user.username, None, "", "web", False)
    with (
        use_actor(actor),
        pytest.raises(UndoConflict, match="unit change cannot be undone"),
    ):
        undo(changed)
    line.delete()
    assert catalog.update_part_type(part, unit="m").unit == "m"


def test_each_call_writes_one_event() -> None:
    cat = catalog.create_category("Fasteners")
    catalog.update_category(cat, description="screws")
    defn = catalog.add_attribute(cat, "thread", "Thread", Type.TEXT)
    catalog.update_attribute(defn, label="Thread size")
    part = catalog.create_part_type(cat, "Screw", "count", {"thread": "M3"})
    catalog.update_part_type(part, notes="n")
    catalog.delete_part_type(part)
    catalog.delete_attribute(defn)
    catalog.delete_category(cat)
    assert events() == [
        "category.create",
        "category.update",
        "attribute.add",
        "attribute.update",
        "part.create",
        "part.update",
        "part.delete",
        "attribute.delete",
        "category.delete",
    ]


def test_category_name_unique_case_insensitive() -> None:
    catalog.create_category("Fasteners")
    with pytest.raises(ValidationError):
        catalog.create_category("fasteners")
    assert events() == ["category.create"]


def test_invalid_attributes_rejected_without_event() -> None:
    cat = make_category()
    catalog.add_attribute(cat, "thread", "Thread", Type.TEXT, required=True)
    before = len(events())
    with pytest.raises(ValidationError):
        catalog.create_part_type(cat, "Screw", "count", {})
    with pytest.raises(ValidationError):
        catalog.create_part_type(cat, "Screw", "count", {"thread": "M3", "x": "1"})
    assert len(events()) == before
    assert not PartType.objects.exists()


def test_attribute_key_is_immutable_and_choices_are_checked() -> None:
    cat = make_category()
    defn = catalog.add_attribute(cat, "kind", "Kind", Type.CHOICE, ["a", "b"])
    assert catalog.update_attribute(defn, label="Kind 2").key == "kind"
    with pytest.raises(ValidationError):
        catalog.add_attribute(cat, "bad", "Bad", Type.CHOICE)
    with pytest.raises(ValidationError):
        catalog.add_attribute(cat, "bad", "Bad", Type.TEXT, ["a"])


def test_attribute_type_locked_once_a_part_has_a_value() -> None:
    cat = make_category()
    defn = catalog.add_attribute(cat, "n", "N", Type.INTEGER)
    catalog.update_attribute(defn, type=Type.TEXT)  # no values yet: allowed
    catalog.create_part_type(cat, "P", "count", {"n": "5"})
    with pytest.raises(catalog.LockedField):
        catalog.update_attribute(defn, type=Type.INTEGER)
    defn.refresh_from_db()
    assert defn.type == Type.TEXT


def test_cannot_drop_a_choice_a_part_stores() -> None:
    cat = make_category()
    defn = catalog.add_attribute(cat, "kind", "Kind", Type.CHOICE, ["a", "b"])
    catalog.create_part_type(cat, "P", "count", {"kind": "a"})
    catalog.update_attribute(defn, choices=["a", "c"])  # b is unused
    with pytest.raises(catalog.LockedField):
        catalog.update_attribute(defn, choices=["b", "c"])


def test_deleted_attribute_values_stay_hidden_and_survive_edits() -> None:
    cat = make_category()
    keep = catalog.add_attribute(cat, "len", "Length", Type.INTEGER)
    gone = catalog.add_attribute(cat, "thread", "Thread", Type.TEXT)
    part = catalog.create_part_type(cat, "Screw", "count", {"len": 10, "thread": "M3"})
    catalog.delete_attribute(gone)

    # The hidden key is unknown to callers but the stored value is not stripped.
    with pytest.raises(ValidationError):
        catalog.update_part_type(part, attributes={"len": 10, "thread": "M4"})
    part = catalog.update_part_type(part, attributes={"len": 12})
    assert part.attributes == {"len": 12, "thread": "M3"}
    assert keep.key == "len"

    # The retired key cannot be redefined while parts still store it.
    with pytest.raises(catalog.LockedField):
        catalog.add_attribute(cat, "thread", "Thread", Type.INTEGER)


def test_supplier_url_must_be_http_or_https() -> None:
    cat = make_category()
    with pytest.raises(ValidationError):
        catalog.create_part_type(
            cat, "P", "count", {}, supplier_url="javascript:alert(1)"
        )
    part = catalog.create_part_type(cat, "P", "count", {}, supplier_url="https://x.io")
    with pytest.raises(ValidationError):
        catalog.update_part_type(part, supplier_url="ftp://x.io")
    assert catalog.update_part_type(part, supplier_url="").supplier_url is None


def test_unit_and_tracking_locked_once_stock_exists() -> None:
    part = make_part()
    catalog.update_part_type(part, unit="g")  # no stock yet
    make_stock(part)
    with pytest.raises(catalog.LockedField):
        catalog.update_part_type(part, unit="m")
    with pytest.raises(catalog.LockedField):
        catalog.update_part_type(part, tracked_individually=True)
    assert catalog.update_part_type(part, unit="g", name="Renamed").name == "Renamed"
    part.refresh_from_db()
    assert (part.unit, part.tracked_individually) == ("g", False)


def test_category_delete_refused_while_it_has_part_types() -> None:
    part = make_part()
    with pytest.raises(catalog.InUse):
        catalog.delete_category(part.category)
    part.delete()
    catalog.delete_category(part.category)


def test_part_delete_refused_when_in_use() -> None:
    stocked = make_part()
    make_stock(stocked, quantity=0)
    with pytest.raises(catalog.InUse):
        catalog.delete_part_type(stocked)

    on_bom = make_part()
    project = Project.objects.create(name="p")
    ProjectLine.objects.create(project=project, part_type=on_bom, quantity=1)
    with pytest.raises(catalog.InUse):
        catalog.delete_part_type(on_bom)

    photographed = make_part()
    photo = make_photo(photographed)
    with pytest.raises(catalog.InUse):
        catalog.delete_part_type(photographed)
    assert PartType.objects.filter(pk=photographed.pk).exists()

    photo.removed_at = timezone.now()
    photo.save()
    catalog.delete_part_type(photographed)
    assert not PartType.objects.filter(pk=photographed.pk).exists()
    assert not photographed.photos.exists()


def test_read_only_actor_refused_by_every_function() -> None:
    cat = make_category()
    defn = AttributeDefinition.objects.create(
        category=cat, key="k", label="K", type="text"
    )
    part = make_part(cat)
    calls = [
        lambda: catalog.create_category("x"),
        lambda: catalog.update_category(cat, name="y"),
        lambda: catalog.delete_category(cat),
        lambda: catalog.add_attribute(cat, "z", "Z", "text"),
        lambda: catalog.update_attribute(defn, label="L"),
        lambda: catalog.delete_attribute(defn),
        lambda: catalog.create_part_type(cat, "n", "count", {}),
        lambda: catalog.update_part_type(part, notes="n"),
        lambda: catalog.delete_part_type(part),
    ]
    with use_actor(READ_ONLY):
        for call in calls:
            with pytest.raises(PermissionDenied):
                call()
    assert not events()


def test_read_only_actor_gets_permission_denied_before_field_errors() -> None:
    part = make_part()
    with use_actor(READ_ONLY), pytest.raises(PermissionDenied):
        catalog.update_part_type(part, bogus=1)
    with pytest.raises(TypeError):
        catalog.update_part_type(part, bogus=1)


def test_attribute_type_change_resets_choices() -> None:
    cat = make_category()
    defn = catalog.add_attribute(cat, "kind", "Kind", Type.CHOICE, ["a", "b"])
    defn = catalog.update_attribute(defn, type=Type.TEXT)
    assert (defn.type, defn.choices) == (Type.TEXT, [])
    with pytest.raises(ValidationError):
        catalog.update_attribute(defn, type=Type.CHOICE)
    defn = catalog.update_attribute(defn, type=Type.CHOICE, choices=["x"])
    assert (defn.type, defn.choices) == (Type.CHOICE, ["x"])


def test_add_attribute_duplicate_live_key_is_a_validation_error() -> None:
    cat = make_category()
    catalog.add_attribute(cat, "k", "K", Type.TEXT)
    with pytest.raises(ValidationError) as exc:
        catalog.add_attribute(cat, "k", "K2", Type.TEXT)
    assert "key" in exc.value.message_dict


def test_category_delete_event_records_deleted_definitions() -> None:
    cat = make_category("Gone")
    defn = catalog.add_attribute(cat, "k", "K", Type.TEXT)
    catalog.delete_category(cat)
    event = AuditEvent.objects.get(action="category.delete")
    deletes = {c.model: c for c in event.changes.filter(op=AuditChange.Op.DELETE)}
    assert deletes["inventory.AttributeDefinition"].object_id == str(defn.pk)
    assert deletes["inventory.AttributeDefinition"].before["key"] == "k"
    assert deletes["inventory.Category"].before["name"] == "Gone"
    assert all(c.after is None for c in deletes.values())
