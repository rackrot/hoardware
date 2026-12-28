"""Audited writes for the location tree (PLAN S5).

`Location.path` is "/<id>/<id>/". `Location.save` only fills it when empty, so a move
rewrites the whole subtree here, in one UPDATE inside the audited transaction.
"""

from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Concat, Substr
from django.utils import timezone

from audit.recorder import audit_action
from inventory.models import Location
from inventory.services.catalog import InUse, InvalidMove

_MAX_PATH = Location._meta.get_field("path").max_length


def _fresh(loc: Location) -> Location:
    return Location.objects.get(pk=loc.pk)


def _check_depth(parent: Location | None) -> None:
    """The new row's id is unknown until insert; reserve room for 20 digits and a slash."""
    if len(parent.path if parent else "/") + 21 > _MAX_PATH:
        raise InvalidMove("Locations are nested too deeply.")


def _save(loc: Location) -> None:
    loc.full_clean()
    loc.save()


@transaction.atomic
def create_location(name: str, parent: Location | None = None) -> Location:
    with audit_action("location.create", name) as a:
        a.require_write()
        parent = _fresh(parent) if parent else None
        _check_depth(parent)
        loc = Location(name=name, parent=parent)
        _save(loc)
        a.created(loc)
        return loc


@transaction.atomic
def rename_location(loc: Location, name: str) -> Location:
    with audit_action("location.rename", loc.name) as a:
        a.require_write()
        loc = _fresh(loc)
        a.track(loc)
        loc.name = name
        _save(loc)
        return loc


@transaction.atomic
def move_location(loc: Location, new_parent: Location | None) -> Location:
    with audit_action("location.move", loc.name) as a:
        a.require_write()
        loc = _fresh(loc)
        new_parent = _fresh(new_parent) if new_parent else None
        old_prefix = loc.path
        if new_parent and new_parent.path.startswith(old_prefix):
            raise InvalidMove(f"Cannot move {loc.name!r} into itself or its subtree.")
        new_prefix = f"{new_parent.path if new_parent else '/'}{loc.pk}/"
        subtree = list(Location.objects.filter(path__startswith=old_prefix))
        deepest = max(len(row.path) for row in subtree)
        if deepest - len(old_prefix) + len(new_prefix) > _MAX_PATH:
            raise InvalidMove("The move would nest locations too deeply.")
        for row in subtree:
            a.track(row)
        loc.parent = new_parent
        loc.full_clean()  # same-name sibling at the destination
        loc.save()
        Location.objects.filter(path__startswith=old_prefix).update(
            path=Concat(Value(new_prefix), Substr("path", len(old_prefix) + 1)),
            updated_at=timezone.now(),
        )
        return _fresh(loc)


@transaction.atomic
def delete_location(loc: Location) -> None:
    with audit_action("location.delete", loc.name) as a:
        a.require_write()
        loc = _fresh(loc)
        if loc.children.exists():
            raise InUse(f"{loc.name!r} has child locations.")
        if loc.stock_items.exists():
            raise InUse(f"{loc.name!r} holds stock rows.")
        a.deleted(loc)
        loc.delete()


@transaction.atomic
def ensure_path(names: list[str]) -> Location:
    """Get or create the chain of locations named by `names`; return the last one."""
    if not names:
        raise ValueError("ensure_path needs at least one name")
    with audit_action("location.ensure_path", "/".join(names)) as a:
        a.require_write()
        parent: Location | None = None
        for name in names:
            siblings = Location.objects.filter(parent=parent)
            loc = (
                siblings.filter(name=name).first()
                or siblings.filter(name__iexact=name).first()
            )
            if loc is None:
                _check_depth(parent)
                loc = Location(name=name, parent=parent)
                _save(loc)
                a.created(loc)
            parent = loc
        return loc
