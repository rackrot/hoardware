"""Transaction-scoped audit recorder (docs/PLAN.md 2.6).

`audit_action` must run inside the caller's `transaction.atomic()`. The outermost action
writes its `AuditEvent` and `AuditChange` rows there, so they commit or roll back together
with the mutations. A nested `audit_action` joins the open action instead of starting a
new one, so nested services produce one event.
"""

import datetime
import decimal
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.db.models.fields.files import FieldFile

from audit.context import ActorContext, actor
from audit.models import AuditChange, AuditEvent

_open_action: ContextVar[AuditAction | None] = ContextVar(
    "audit_open_action", default=None
)

Snapshot = dict[str, Any]
Key = tuple[str, str]


def _jsonable(value: Any) -> Any:
    match value:
        case None | bool() | int() | float() | str():
            return value
        case datetime.datetime() | datetime.date() | datetime.time():
            return value.isoformat()
        case decimal.Decimal() | uuid.UUID():
            return str(value)
        case FieldFile():
            return value.name
        case dict():
            return {str(k): _jsonable(v) for k, v in value.items()}
        case list() | tuple():
            return [_jsonable(v) for v in value]
        case _:
            return str(value)


def snapshot(obj: models.Model) -> Snapshot:
    """Concrete fields keyed by attname (FKs as ids), with JSON-safe values."""
    return {
        f.attname: _jsonable(getattr(obj, f.attname)) for f in obj._meta.concrete_fields
    }


def _key(obj: models.Model) -> Key:
    if obj.pk is None:
        raise ValueError(
            f"{obj._meta.label} instance has no pk; save it before recording"
        )
    return obj._meta.label, str(obj.pk)


@dataclass
class _Entry:
    obj: models.Model
    before: Snapshot | None  # None: the row did not exist before this action
    deleted: bool = False


class AuditAction:
    def __init__(self, action: str, summary: str, ctx: ActorContext) -> None:
        self.action = action
        self.summary = summary
        self.ctx = ctx
        self._entries: dict[Key, _Entry] = {}  # insertion order is first-touch order
        self.event_id: int | None = None  # set on flush; stays None if nothing changed

    def require_write(self) -> None:
        if self.ctx.read_only:
            raise PermissionDenied("This session is read-only.")

    def track(self, obj: models.Model) -> None:
        """Snapshot `obj` before mutating it. The first snapshot per row wins.

        The snapshot comes from the in-memory instance, so services must track a row they
        just fetched inside the transaction, not a stale copy.
        """
        key = _key(obj)
        if key not in self._entries:
            self._entries[key] = _Entry(obj, snapshot(obj))

    def created(self, obj: models.Model) -> None:
        key = _key(obj)
        if key not in self._entries:
            self._entries[key] = _Entry(obj, None)

    def deleted(self, obj: models.Model) -> None:
        """Call before `obj.delete()`, while the row and its pk still exist."""
        key = _key(obj)
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _Entry(obj, snapshot(obj), deleted=True)
        else:
            entry.deleted = True

    def _changes(
        self,
    ) -> Iterator[tuple[Key, AuditChange.Op, Snapshot | None, Snapshot | None]]:
        """Derive changes from the database, not from the flags.

        The flags only say what the caller intended. An inner savepoint may have rolled
        back a create or a delete that the caller then swallowed, so the row's actual
        presence decides. Re-reading also sees writes made with update()/F().
        """
        for key, entry in self._entries.items():
            model = type(entry.obj)
            row = model._base_manager.filter(pk=key[1]).first()
            if row is None:
                if entry.before is None:  # created, then gone again
                    continue
                if entry.deleted:
                    yield key, AuditChange.Op.DELETE, entry.before, None
                    continue
                raise RuntimeError(
                    f"{key[0]} {key[1]} no longer exists; call a.deleted() before deleting"
                )
            after = snapshot(row)
            if entry.before is None:
                yield key, AuditChange.Op.CREATE, None, after
                continue
            changed = [f for f in after if after[f] != entry.before[f]]
            if changed:
                yield (
                    key,
                    AuditChange.Op.UPDATE,
                    {f: entry.before[f] for f in changed},
                    {f: after[f] for f in changed},
                )

    def _flush(self) -> None:
        changes = list(self._changes())
        if not changes:
            return
        event = AuditEvent.objects.create(
            user_id=self.ctx.user_id,
            username=self.ctx.username,
            token_id=self.ctx.token_id,
            token_name=self.ctx.token_name,
            source=self.ctx.source,
            request_id=self.ctx.request_id,
            request_hash=self.ctx.request_hash,
            action=self.action,
            summary=self.summary,
        )
        self.event_id = event.pk
        AuditChange.objects.bulk_create(
            AuditChange(
                event=event,
                seq=seq,
                model=key[0],
                object_id=key[1],
                op=op,
                before=before,
                after=after,
            )
            for seq, (key, op, before, after) in enumerate(changes)
        )


@contextmanager
def audit_action(action: str, summary: str = "") -> Iterator[AuditAction]:
    outer = _open_action.get()
    if (
        outer is not None
    ):  # nested service: join the open action, ignore this name and summary
        yield outer
        return
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("audit_action must run inside transaction.atomic()")
    current = AuditAction(action, summary, actor())
    token = _open_action.set(current)
    try:
        yield current
    finally:
        _open_action.reset(token)
    current._flush()  # not reached when an exception is propagating
