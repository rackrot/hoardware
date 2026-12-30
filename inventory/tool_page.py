"""What the tool page and the Tools list show about take-outs, condition, write-off and
kit contents."""

from typing import Any

from django.db.models import Sum

from inventory.forms_tools import (
    ConditionForm,
    KitForm,
    ReturnForm,
    TakeOutForm,
    WriteOffForm,
)
from inventory.labels import location_paths, unit_names
from inventory.models import Checkout, KitItem, PartType, StockItem
from inventory.services import tools
from inventory.units import format_amount

_CONDITION_LOOK = {
    StockItem.Condition.OK: ("ok", "circle-check"),
    StockItem.Condition.NEEDS_REPAIR: ("warn", "triangle-alert"),
    StockItem.Condition.BROKEN: ("error", "octagon-x"),
}


def condition_badge(condition: str) -> dict[str, str]:
    status, icon = _CONDITION_LOOK[condition]
    return {
        "status": status,
        "icon": icon,
        "text": StockItem.Condition(condition).label,
    }


def missing_badge(missing: int) -> dict[str, str] | None:
    if not missing:
        return None
    return {"status": "short", "icon": "package-minus", "text": f"{missing} missing"}


def _who(checkout: Checkout) -> str:
    return checkout.project.name if checkout.project_id else checkout.holder


def _open_checkouts(parts: list[PartType]) -> list[Checkout]:
    taken = Checkout.objects.filter(
        stock_item__part_type__in=parts, returned_at=None
    ).select_related("project", "stock_item")
    return list(taken)


class ToolPage:
    """One tool's rows and open take-outs, and the forms offered on them.

    `key` tells an individual tool's units apart (the stock item id); a counted tool has
    one set of forms, with `key` None.
    """

    def __init__(self, part: PartType) -> None:
        self.part = part
        self.counted = not part.tracked_individually
        self.rows = list(part.stock_items.select_related("location").order_by("pk"))
        self.paths = location_paths([item.location for item in self.rows])
        self.out = _open_checkouts([part])
        self.contents: dict[int, list[KitItem]] = {}
        for line in KitItem.objects.filter(stock_item__part_type=part):
            self.contents.setdefault(line.stock_item_id, []).append(line)
        self.names = unit_names(self.rows, self.paths)
        self.free = {
            item.pk: item.quantity
            - sum(c.quantity for c in self.out if c.stock_item_id == item.pk)
            for item in self.rows
        }

    def _amount(self, quantity: int) -> str:
        return format_amount(quantity, self.part.unit)

    def _options(self, key: int | None) -> dict[str, Any]:
        return {"counted": self.counted, "auto_id": f"id_%s_{key or 0}"}

    def take_out_form(self, key: int | None, data: Any = None) -> TakeOutForm:
        rows = (
            [
                (pk, f"{self.names[pk]}: {self._amount(free)} in place")
                for pk, free in self.free.items()
                if free > 0
            ]
            if self.counted
            else [(key, self.names.get(key, ""))]
        )
        initial = {"seen": tools.last_checkout(self.part)}
        return TakeOutForm(data, rows=rows, initial=initial, **self._options(key))

    def condition_form(self, key: int, data: Any = None) -> ConditionForm:
        current = next((r.condition for r in self.rows if r.pk == key), None)
        return ConditionForm(
            data,
            initial={"item": key, "condition": current},
            auto_id=f"id_%s_{key}",
        )

    def kit_form(self, key: int, data: Any = None) -> KitForm:
        lines = self.contents.get(key, [])
        return KitForm(
            data,
            initial={"item": key, "seen": tools.kit_version(lines)},
            lines=[
                {"name": i.name, "quantity": i.quantity, "missing": i.missing}
                for i in lines
            ],
        )

    def write_off_form(self, key: int | None, data: Any = None) -> WriteOffForm:
        if self.counted:
            sources = [
                (f"item:{pk}", f"{self.names[pk]}: {self._amount(free)} in place")
                for pk, free in self.free.items()
                if free > 0
            ] + [
                (
                    f"out:{c.pk}",
                    f"{_who(c)} ({self.names[c.stock_item_id]}): "
                    f"{self._amount(c.quantity)} out",
                )
                for c in self.out
            ]
        else:
            sources = [(f"item:{key}", self.names.get(key, ""))]
        return WriteOffForm(
            data,
            sources=sources,
            initial={"seen": self.part.on_hand},
            **self._options(key),
        )

    def return_form(self, checkout: Checkout, data: Any = None) -> ReturnForm:
        return ReturnForm(
            data,
            initial={
                # Display units: a tool is counted, so these are the base units.
                "quantity": checkout.quantity,
                "seen": checkout.quantity,
            },
            counted=self.counted,
            auto_id=f"id_%s_return{checkout.pk}",
        )

    def context(self, refused: tuple | None) -> dict[str, Any]:
        """`refused` is `(kind, key, bound form)` for a form that was not accepted."""

        def form(kind: str, key: int | None, make):
            if refused and refused[:2] == (kind, key):
                return refused[2]
            return make()

        def takeout(c: Checkout) -> dict[str, Any]:
            return {
                "checkout": c,
                "who": _who(c),
                "from": self.names[c.stock_item_id] if len(self.rows) > 1 else "",
                "amount": self._amount(c.quantity),
                "form": form("return", c.pk, lambda: self.return_form(c)),
            }

        def write_off(key: int | None):
            return form("write_off", key, lambda: self.write_off_form(key))

        def take_out(key: int | None):
            return form("take_out", key, lambda: self.take_out_form(key))

        if self.counted:
            owned = sum(item.quantity for item in self.rows)
            out = sum(c.quantity for c in self.out)
            return {
                "counted": True,
                "in_place": self._amount(owned - out),
                "out": self._amount(out),
                "owned": self._amount(owned),
                "homes": [
                    (item.location_id, self.names[item.pk])
                    for item in self.rows
                    if item.quantity
                ],
                "takeouts": [takeout(c) for c in self.out],
                "take_out_form": take_out(None) if owned > out else None,
                "write_off_form": write_off(None) if owned else None,
            }
        live = [item for item in self.rows if item.quantity]
        units = []
        for item in live:
            taken = next((c for c in self.out if c.stock_item_id == item.pk), None)
            units.append(
                {
                    "item": item,
                    "name": self.names[item.pk] if len(live) > 1 else "",
                    "home": self.paths[item.location_id],
                    "takeout": takeout(taken) if taken else None,
                    "broken": item.condition == StockItem.Condition.BROKEN,
                    "condition": condition_badge(item.condition),
                    "take_out_form": None if taken else take_out(item.pk),
                    "condition_form": form(
                        "condition",
                        item.pk,
                        lambda item=item: self.condition_form(item.pk),
                    ),
                    "write_off_form": write_off(item.pk),
                }
            )
        # A written-off unit keeps its list, so that it can still be cleared.
        listed = [i for i in self.rows if i.quantity or i.pk in self.contents]
        kits = [
            {
                "pk": item.pk,
                "name": self.names[item.pk] if len(listed) > 1 else "",
                "items": self.contents.get(item.pk, []),
                "badge": missing_badge(
                    sum(i.missing for i in self.contents.get(item.pk, []))
                ),
                "form": form("kit", item.pk, lambda item=item: self.kit_form(item.pk)),
            }
            for item in listed
        ]
        return {"counted": False, "units": units, "kits": kits}


def tool_context(part: PartType, refused: tuple | None) -> dict[str, Any] | None:
    """The take-out and condition panels of a tool's page; None without stock rows."""
    if not part.is_tool:
        return None
    page = ToolPage(part)
    return page.context(refused) if page.rows else None


def whereabouts(
    parts: list[PartType], codes: dict[int, str]
) -> dict[int, dict[str, Any]]:
    """Part id to where its units are and the worst condition, for the Tools list. Each
    part has its stock rows prefetched as `stocked`."""
    taken: dict[int, list[Checkout]] = {}
    for c in _open_checkouts(parts):
        taken.setdefault(c.stock_item.part_type_id, []).append(c)
    missing = dict(
        KitItem.objects.filter(
            stock_item__part_type__in=parts, stock_item__quantity__gt=0
        )
        .values_list("stock_item__part_type")
        .annotate(Sum("missing"))
    )
    found = {}
    for part in parts:
        out = sum(c.quantity for c in taken.get(part.pk, []))
        state: dict[str, Any] = {"where": "In place" if part.on_hand else ""}
        if out:
            text = (
                "Out"
                if part.tracked_individually and part.on_hand == 1
                else f"{out} of {format_amount(part.on_hand, part.unit)} out"
            )
            state["badge"] = {"status": "info", "icon": "user", "text": text}
            state["where"] = ", ".join(
                dict.fromkeys(
                    _who(c)
                    + (f" [{code}]" if (code := codes.get(c.stock_item_id)) else "")
                    for c in taken[part.pk]
                )
            )
        units = [i.condition for i in part.stocked if i.quantity]
        if part.tracked_individually and units:
            worst = max(units, key=StockItem.Condition.values.index)
            state["condition"] = condition_badge(worst)
        state["missing"] = missing_badge(missing.get(part.pk, 0))
        found[part.pk] = state
    return found
