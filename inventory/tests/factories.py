"""Small row builders shared by inventory and projects tests."""

from itertools import count

from inventory.models import Category, Location, PartPhoto, PartType, StockItem

_seq = count(1)


def make_category(name: str | None = None) -> Category:
    return Category.objects.create(name=name or f"Category {next(_seq)}")


def make_part(
    category: Category | None = None, name: str | None = None, **kwargs
) -> PartType:
    kwargs.setdefault("unit", PartType.Unit.COUNT)
    return PartType.objects.create(
        category=category or make_category(),
        name=name or f"Part {next(_seq)}",
        **kwargs,
    )


def make_location(name: str | None = None, parent: Location | None = None) -> Location:
    return Location.objects.create(name=name or f"Location {next(_seq)}", parent=parent)


def make_stock(
    part: PartType,
    location: Location | None = None,
    quantity: int = 1,
    **kwargs,
) -> StockItem:
    return StockItem.objects.create(
        part_type=part,
        location=location or make_location(),
        quantity=quantity,
        **kwargs,
    )


def make_photo(part: PartType, sha256: str | None = None, **kwargs) -> PartPhoto:
    n = next(_seq)
    return PartPhoto.objects.create(
        part_type=part,
        file=f"photos/aa/{n}.webp",
        thumb=f"photos/aa/{n}_thumb.webp",
        sha256=sha256 or f"{n:064x}",
        bytes=1,
        width=1,
        height=1,
        **kwargs,
    )
