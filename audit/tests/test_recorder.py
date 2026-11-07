import json

import pytest
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import PermissionDenied
from django.db import transaction

from audit.context import ActorContext, use_actor
from audit.models import AuditChange, AuditEvent
from audit.recorder import audit_action, snapshot

pytestmark = pytest.mark.django_db


def changes(event: AuditEvent) -> list[AuditChange]:
    return list(event.changes.all())


def test_update_records_only_changed_fields() -> None:
    group = Group.objects.create(name="a")
    user = User.objects.create_user("maker", first_name="Old")

    with audit_action("user.rename", "Renamed") as a:
        a.track(user)
        user.first_name = "New"
        user.save()

    (event,) = AuditEvent.objects.all()
    (change,) = changes(event)
    assert (event.action, event.summary) == ("user.rename", "Renamed")
    assert (change.model, change.object_id, change.op) == (
        "auth.User",
        str(user.pk),
        "update",
    )
    assert change.before == {"first_name": "Old"}
    assert change.after == {"first_name": "New"}
    assert group.pk  # untouched rows never appear


def test_no_op_write_records_nothing() -> None:
    group = Group.objects.create(name="a")

    with audit_action("group.noop") as a:
        a.track(group)
        group.save()

    assert not AuditEvent.objects.exists()
    assert not AuditChange.objects.exists()


def test_first_snapshot_wins_and_last_state_is_recorded() -> None:
    group = Group.objects.create(name="a")

    with audit_action("group.rename") as a:
        a.track(group)
        group.name = "b"
        group.save()
        a.track(group)
        group.name = "c"
        group.save()

    (change,) = AuditChange.objects.all()
    assert (change.before, change.after) == ({"name": "a"}, {"name": "c"})


def test_update_via_queryset_is_seen_because_tracked_rows_are_reread() -> None:
    group = Group.objects.create(name="a")

    with audit_action("group.rename") as a:
        a.track(group)
        Group.objects.filter(pk=group.pk).update(name="b")

    (change,) = AuditChange.objects.all()
    assert change.after == {"name": "b"}


def test_create_and_delete_are_recorded() -> None:
    doomed = Group.objects.create(name="doomed")

    with audit_action("group.swap") as a:
        new = Group.objects.create(name="new")
        a.created(new)
        a.deleted(doomed)
        doomed_pk = doomed.pk
        doomed.delete()

    event = AuditEvent.objects.get()
    created, deleted = changes(event)
    assert (created.seq, created.op, created.before) == (0, "create", None)
    assert created.after == {"id": new.pk, "name": "new"}
    assert (deleted.seq, deleted.op, deleted.object_id, deleted.after) == (
        1,
        "delete",
        str(doomed_pk),
        None,
    )
    assert deleted.before == {"id": doomed_pk, "name": "doomed"}


def test_create_then_update_is_a_single_create_with_final_values() -> None:
    with audit_action("group.make") as a:
        group = Group.objects.create(name="a")
        a.created(group)
        a.track(group)
        group.name = "b"
        group.save()

    (change,) = AuditChange.objects.all()
    assert change.op == "create"
    assert change.before is None
    assert change.after == {"id": group.pk, "name": "b"}


def test_create_then_delete_cancels_out() -> None:
    with audit_action("group.flash") as a:
        group = Group.objects.create(name="a")
        a.created(group)
        a.deleted(group)
        group.delete()

    assert not AuditEvent.objects.exists()


def test_delete_then_recreate_same_pk_is_an_update() -> None:
    group = Group.objects.create(name="a")
    pk = group.pk

    with audit_action("group.replace") as a:
        a.deleted(group)
        group.delete()
        again = Group.objects.create(pk=pk, name="b")
        a.created(again)

    (change,) = AuditChange.objects.all()
    assert (change.op, change.before, change.after) == (
        "update",
        {"name": "a"},
        {"name": "b"},
    )


def test_nested_actions_join_into_one_event() -> None:
    def inner_service(name: str) -> Group:
        with transaction.atomic(), audit_action("inner.ignored", "ignored") as a:
            group = Group.objects.create(name=name)
            a.created(group)
            return group

    with transaction.atomic(), audit_action("outer.import", "Imported") as a:
        first = inner_service("one")
        second = inner_service("two")
        a.track(first)
        first.name = "uno"
        first.save()

    event = AuditEvent.objects.get()
    assert (event.action, event.summary) == ("outer.import", "Imported")
    created_first, created_second = changes(event)
    assert (created_first.op, created_first.after["name"]) == ("create", "uno")
    assert (created_second.op, created_second.after["name"]) == ("create", "two")
    assert second.pk != first.pk


def test_sequential_actions_each_write_their_own_event() -> None:
    for name in ("one", "two"):
        with audit_action("group.make") as a:
            a.created(Group.objects.create(name=name))

    assert AuditEvent.objects.count() == 2


def test_exception_inside_action_writes_no_event() -> None:
    group = Group.objects.create(name="a")

    with pytest.raises(RuntimeError, match="boom"), audit_action("group.rename") as a:
        a.track(group)
        group.name = "b"
        group.save()
        raise RuntimeError("boom")

    assert not AuditEvent.objects.exists()


def test_exception_in_nested_action_writes_no_event_and_clears_the_stack() -> None:
    with pytest.raises(RuntimeError), audit_action("outer"), audit_action("inner") as a:
        a.created(Group.objects.create(name="a"))
        raise RuntimeError

    with audit_action("fresh") as a:
        a.created(Group.objects.create(name="b"))

    assert list(AuditEvent.objects.values_list("action", flat=True)) == ["fresh"]


def test_row_removed_without_deleted_call_fails_loudly() -> None:
    group = Group.objects.create(name="a")

    with (
        pytest.raises(RuntimeError, match="a.deleted"),
        audit_action("group.drop") as a,
    ):
        a.track(group)
        Group.objects.filter(pk=group.pk).delete()


def test_unsaved_object_is_rejected() -> None:
    with audit_action("group.bad") as a, pytest.raises(ValueError, match="no pk"):
        a.track(Group(name="a"))


@pytest.mark.django_db(transaction=True)
def test_outside_a_transaction_is_rejected() -> None:
    with (
        pytest.raises(RuntimeError, match="transaction.atomic"),
        audit_action("group.bad"),
    ):
        pass


def test_require_write_raises_for_read_only_actor() -> None:
    ctx = ActorContext(None, "reader", 3, "ro-token", "mcp", True)

    with (
        use_actor(ctx),
        audit_action("stock.adjust") as a,
        pytest.raises(PermissionDenied),
    ):
        a.require_write()


def test_require_write_passes_for_writable_actor() -> None:
    with audit_action("stock.adjust") as a:
        a.require_write()


def test_actor_is_stamped_without_extra_queries(
    user, django_assert_num_queries
) -> None:
    group = Group.objects.create(name="a")
    ctx = ActorContext(user.pk, user.username, 7, "ci-token", "mcp", False)

    # the test's own update, then one re-read, one event insert, one change insert
    with (
        use_actor(ctx),
        django_assert_num_queries(4),
        audit_action("group.rename") as a,
    ):
        a.track(group)
        Group.objects.filter(pk=group.pk).update(name="b")

    event = AuditEvent.objects.get()
    assert (event.user_id, event.username) == (user.pk, "maker")
    assert (event.token_id, event.token_name, event.source) == (7, "ci-token", "mcp")


def test_system_actor_is_stamped_by_default() -> None:
    with audit_action("group.make") as a:
        a.created(Group.objects.create(name="a"))

    event = AuditEvent.objects.get()
    assert (event.user_id, event.username, event.token_id, event.source) == (
        None,
        "system",
        None,
        "system",
    )


def test_snapshot_is_json_safe_and_keyed_by_attname() -> None:
    user = User.objects.create_user("maker")
    permission = Permission.objects.first()

    user_snapshot = snapshot(user)
    permission_snapshot = snapshot(permission)

    assert json.loads(json.dumps(user_snapshot)) == user_snapshot
    assert user_snapshot["username"] == "maker"
    assert user_snapshot["is_staff"] is False
    assert user_snapshot["last_login"] is None
    assert user_snapshot["date_joined"] == user.date_joined.isoformat()
    assert permission_snapshot["content_type_id"] == permission.content_type_id


def test_rolled_back_create_that_the_caller_swallows_is_not_recorded() -> None:
    with audit_action("group.try") as a:
        try:
            with transaction.atomic():
                group = Group.objects.create(name="ghost")
                a.created(group)
                raise RuntimeError
        except RuntimeError:
            pass

    assert not Group.objects.filter(name="ghost").exists()
    assert not AuditEvent.objects.exists()


def test_rolled_back_delete_that_the_caller_swallows_is_not_recorded() -> None:
    group = Group.objects.create(name="stays")
    other = Group.objects.create(name="a")

    with audit_action("group.try") as a:
        a.track(other)
        Group.objects.filter(pk=other.pk).update(name="b")
        try:
            with transaction.atomic():
                a.deleted(group)
                group.delete()
                raise RuntimeError
        except RuntimeError:
            pass

    assert Group.objects.filter(name="stays").exists()
    (change,) = AuditChange.objects.all()
    assert (change.op, change.object_id) == ("update", str(other.pk))
