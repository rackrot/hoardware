"""Audited writes for tools: maintenance jobs, take-outs, returns, condition, write-off
and kit contents.

Every function runs in its own transaction, refuses a read-only actor first and re-reads
the rows it works on. Rows are recorded one by one, never through a cascade, so undo gets
every one of them back. Refusals raise `StockError`.
"""

import datetime
import hashlib
from collections.abc import Iterable

from django.db import transaction
from django.db.models import Max
from django.db.models.functions import Lower
from django.utils import timezone

from audit.recorder import AuditAction, audit_action
from inventory.models import (
    Checkout,
    KitItem,
    MaintenanceLog,
    MaintenanceTask,
    PartType,
    StockItem,
    TaskSupply,
)
from inventory.services import stock
from inventory.services.stock import HOLDING_STATUSES, StockError
from inventory.units import format_amount
from projects.models import Project


def save_job(
    item: StockItem | None,
    *,
    name: str,
    every_days: int | None = None,
    due_on: datetime.date | None = None,
    notes: str = "",
    supplies: Iterable[tuple[PartType, int]] = (),
    job: MaintenanceTask | None = None,
) -> MaintenanceTask:
    """Add a job to the tool row `item`, or replace `job` (which stays on its tool and is
    no longer finished). `supplies` is the whole list of `(part, base units)`."""
    with (
        transaction.atomic(),
        audit_action("job.update" if job else "job.create") as a,
    ):
        a.require_write()
        if job is None:
            item = StockItem.objects.select_related("part_type").get(pk=item.pk)
            tool = item.part_type
            if not (tool.is_tool and tool.tracked_individually):
                raise StockError(
                    f"{tool.name}: jobs are only for individually tracked tools"
                )
            job = MaintenanceTask(stock_item=item)
        else:
            job = MaintenanceTask.objects.select_related("stock_item__part_type").get(
                pk=job.pk
            )
            tool = job.stock_item.part_type
            a.track(job)
        new = job.pk is None
        job.name, job.every_days, job.due_on = name, every_days, due_on
        job.notes, job.finished = notes, False
        job.full_clean()
        job.save()
        if new:
            a.created(job)

        wanted: dict[int, int] = {}
        for part, quantity in supplies:
            part = PartType.objects.get(pk=part.pk)
            if part.is_tool:
                raise StockError(f"{part.name} is a tool, so it is not a supply")
            if part.pk in wanted:
                raise StockError(f"{part.name} is listed twice")
            stock._require_int(quantity, "amount", minimum=1)
            wanted[part.pk] = quantity
        for supply in job.supplies.all():
            quantity = wanted.pop(supply.part_id, None)
            if quantity is None:
                a.deleted(supply)
                supply.delete()
            elif quantity != supply.quantity:
                a.track(supply)
                supply.quantity = quantity
                supply.save()
        for part_id, quantity in wanted.items():
            a.created(
                TaskSupply.objects.create(task=job, part_id=part_id, quantity=quantity)
            )
        a.summary = f"{'Added' if new else 'Saved'} job {job.name} for {tool.name}"
        return job


def delete_job(job: MaintenanceTask) -> None:
    """Delete a job with its supplies and history."""
    with transaction.atomic(), audit_action("job.delete") as a:
        a.require_write()
        job = MaintenanceTask.objects.select_related("stock_item__part_type").get(
            pk=job.pk
        )
        for row in (*job.supplies.all(), *job.logs.all(), job):
            a.deleted(row)
        a.summary = f"Deleted job {job.name} for {job.stock_item.part_type.name}"
        job.supplies.all().delete()
        job.logs.all().delete()
        job.delete()


def _take(part: PartType, quantity: int, reason: str) -> None:
    """Remove `quantity` (no more than is available) from the smallest rows first."""
    rows = StockItem.objects.filter(part_type=part, quantity__gt=0)
    for row in rows.order_by("quantity", "pk"):
        if not quantity:
            return
        taken = min(quantity, row.quantity)
        stock.adjust(row, -taken, reason=reason)
        quantity -= taken


def done(
    job: MaintenanceTask,
    done_on: datetime.date,
    *,
    note: str = "",
    amounts: dict[int, int] | None = None,
    seen: int | None = None,
) -> tuple[MaintenanceLog, list[str]]:
    """Log one run of `job`, take its supplies from stock and set what is due next.

    `amounts` (part id to base units) replaces a supply's usual amount. No more than is
    available is ever taken: the second value says what was cut short and who holds the
    rest. One audit event, so one undo reverses all of it. `seen` is the id of the job's
    last log the caller saw (0 for none); a newer one refuses the run.
    """
    with transaction.atomic(), audit_action("job.done") as a:
        a.require_write()
        job = MaintenanceTask.objects.select_related("stock_item__part_type").get(
            pk=job.pk
        )
        tool = job.stock_item.part_type
        if not job.stock_item.quantity:
            raise StockError(f"{tool.name} is written off")
        if done_on > timezone.localdate():
            raise StockError("The date done cannot be in the future.")
        if seen is not None and job.logs.filter(pk__gt=seen).exists():
            raise StockError(f"{job.name} was already done since this page was opened.")
        if job.finished:
            raise StockError(f"{job.name} is already finished")
        amounts = amounts or {}
        supplies = list(
            job.supplies.select_related("part").order_by(Lower("part__name"), "pk")
        )
        if amounts.keys() - {s.part_id for s in supplies}:
            raise StockError(f"{job.name}: an amount is for a part it does not use")
        used, short = [], []
        for supply in supplies:
            part = supply.part
            wanted = amounts.get(part.pk, supply.quantity)
            stock._require_int(wanted, "amount", minimum=0)
            take = min(wanted, stock.available(part))
            if take < wanted:
                held = stock.holders(part)
                short.append(
                    f"{part.name}: took {format_amount(take, part.unit)} of "
                    f"{format_amount(wanted, part.unit)}; "
                    + (
                        f"the rest is reserved by {held}"
                        if held
                        else "no more in stock"
                    )
                )
            if take:
                _take(part, take, job.name)
                used.append(f"{part.name} {format_amount(take, part.unit)}")
        log = MaintenanceLog(task=job, done_on=done_on, note=note, used=", ".join(used))
        log.full_clean()
        log.save()
        a.created(log)
        if job.every_days:
            a.track(job)
            job.due_on = done_on + datetime.timedelta(days=job.every_days)
            job.save()
        elif job.due_on:
            a.track(job)
            job.finished = True
            job.save()
        a.summary = f"Done: {job.name} on {tool.name}"  # last: `adjust` sets its own
        return log, short


def _tool_row(item: StockItem) -> StockItem:
    """The row, freshly read, with its part; refused unless that is a tool."""
    item = StockItem.objects.select_related("part_type").get(pk=item.pk)
    if not item.part_type.is_tool:
        raise StockError(f"{item.part_type.name} is not a tool")
    return item


def last_checkout(part: PartType) -> int:
    """The id of the tool's newest take-out, 0 for none: what a form was shown with."""
    taken = Checkout.objects.filter(stock_item__part_type=part)
    return taken.aggregate(m=Max("pk"))["m"] or 0


def take_out(
    item: StockItem,
    quantity: int = 1,
    *,
    project: Project | None = None,
    holder: str = "",
    seen: int | None = None,
) -> Checkout:
    """Record that units of a tool row are out, for an open project or with a named person.
    Stock, location and availability stay as they are. `seen` is `last_checkout` as the
    caller saw it; a newer take-out refuses this one."""
    with transaction.atomic(), audit_action("tool.take_out") as a:
        a.require_write()
        item = _tool_row(item)
        tool = item.part_type
        if seen is not None and last_checkout(tool) > seen:
            raise StockError(
                f"{tool.name} was already taken out since this page was opened."
            )
        stock._require_int(quantity, "quantity", minimum=1)
        holder = holder.strip()
        if bool(project) == bool(holder):
            raise StockError("Give a project or a name, not both.")
        if len(holder) > Checkout._meta.get_field("holder").max_length:
            raise StockError("That name is too long.")
        if project:
            project = Project.objects.get(pk=project.pk)
            if project.status not in HOLDING_STATUSES:
                raise StockError(f"{project.name} is {project.status}")
        free = item.quantity - stock.out_quantity(item.pk)
        if quantity > free:
            raise StockError(f"{tool.name}: only {free} in place")
        checkout = Checkout.objects.create(
            stock_item=item, quantity=quantity, project=project, holder=holder
        )
        a.created(checkout)
        who = project.name if project else holder
        a.summary = (
            f"Took out {format_amount(quantity, tool.unit)} of {tool.name} for {who}"
        )
        return checkout


def _close(a: AuditAction, checkout: Checkout, quantity: int) -> None:
    """End `quantity` of an open take-out. A part of it is split off as a returned row."""
    a.track(checkout)
    now = timezone.now()
    if quantity == checkout.quantity:
        checkout.returned_at = now
        checkout.save(update_fields=["returned_at"])
        return
    checkout.quantity -= quantity
    checkout.save(update_fields=["quantity"])
    a.created(
        Checkout.objects.create(
            stock_item_id=checkout.stock_item_id,
            quantity=quantity,
            project_id=checkout.project_id,
            holder=checkout.holder,
            taken_at=checkout.taken_at,
            returned_at=now,
        )
    )


def return_tool(
    checkout: Checkout, quantity: int | None = None, *, seen: int | None = None
) -> None:
    """Return all of a take-out, or `quantity` of it. `seen` is the number out as the
    caller saw it; a different one refuses the return."""
    with transaction.atomic(), audit_action("tool.return") as a:
        a.require_write()
        checkout = Checkout.objects.select_related("stock_item__part_type").get(
            pk=checkout.pk
        )
        tool = checkout.stock_item.part_type
        if checkout.returned_at:
            raise StockError(f"{tool.name} was already returned")
        if seen is not None and seen != checkout.quantity:
            raise StockError(
                f"{tool.name} was already returned in part since this page was opened."
            )
        quantity = checkout.quantity if quantity is None else quantity
        stock._require_int(quantity, "quantity", minimum=1)
        if quantity > checkout.quantity:
            raise StockError(f"{tool.name}: only {checkout.quantity} are out")
        _close(a, checkout, quantity)
        a.summary = f"Returned {format_amount(quantity, tool.unit)} of {tool.name}"


def set_condition(item: StockItem, condition: str) -> None:
    """Record whether an individually tracked tool is usable."""
    with transaction.atomic(), audit_action("tool.condition") as a:
        a.require_write()
        item = _tool_row(item)
        tool = item.part_type
        if not tool.tracked_individually:
            raise StockError(
                f"{tool.name}: condition is only for individually tracked tools"
            )
        if condition not in StockItem.Condition.values:
            raise StockError("condition must be ok, needs_repair or broken")
        if condition == item.condition:
            return
        a.track(item)
        item.condition = condition
        item.save(update_fields=["condition", "updated_at"])
        label = StockItem.Condition(condition).label
        a.summary = f"Condition of {tool.name}: {label}"


def kit_version(items: Iterable[KitItem]) -> str:
    """What a kit's edit form was shown with, so a stale one is refused."""
    text = repr([(i.pk, i.name, i.quantity, i.missing) for i in items])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def set_kit(
    item: StockItem,
    lines: Iterable[tuple[str, int, int]],
    *,
    seen: str | None = None,
) -> None:
    """Replace the contents checklist of one individually tracked tool with `lines` of
    `(name, quantity, missing)`. A line is matched to the old one by its name. `seen` is
    `kit_version` as the caller saw it; a changed list refuses this one."""
    with transaction.atomic(), audit_action("tool.kit") as a:
        a.require_write()
        item = _tool_row(item)
        tool = item.part_type
        if not tool.tracked_individually:
            raise StockError(
                f"{tool.name}: contents are only for individually tracked tools"
            )
        current = list(item.kit_items.all())
        if seen is not None and seen != kit_version(current):
            raise StockError(
                f"The contents of {tool.name} changed since this page was opened."
            )
        wanted: dict[str, dict] = {}
        for name, quantity, missing in lines:
            name = name.strip()
            if not name:
                raise StockError("Give every item a name.")
            if len(name) > KitItem._meta.get_field("name").max_length:
                raise StockError("That name is too long.")
            if name.casefold() in wanted:
                raise StockError(f"{name} is listed twice")
            stock._require_int(quantity, "quantity", minimum=1)
            stock._require_int(missing, "missing", minimum=0)
            if missing > quantity:
                raise StockError(f"{name}: more are missing than the kit holds")
            wanted[name.casefold()] = {
                "name": name,
                "quantity": quantity,
                "missing": missing,
            }
        kept = []
        for line in current:  # deletions first, so that their names are free
            values = wanted.pop(line.name.casefold(), None)
            if values is None:
                a.deleted(line)
                line.delete()
            else:
                kept.append((line, values))
        for line, values in kept:
            if any(getattr(line, field) != value for field, value in values.items()):
                a.track(line)
                for field, value in values.items():
                    setattr(line, field, value)
                line.save()
        for values in wanted.values():
            a.created(KitItem.objects.create(stock_item=item, **values))
        a.summary = f"Saved the contents of {tool.name}"


def write_off(
    item: StockItem,
    quantity: int,
    reason: str,
    *,
    checkout: Checkout | None = None,
    seen: int | None = None,
) -> None:
    """Remove lost or discarded units from stock, in one event with one undo.

    An individual tool's take-out is closed. For a counted tool the units come from the
    open take-out `checkout`, or from those in place. `seen` is the part's `on_hand` as
    the caller saw it; a different one refuses the write-off.
    """
    with transaction.atomic(), audit_action("tool.write_off") as a:
        a.require_write()
        item = _tool_row(item)
        tool = item.part_type
        if seen is not None and seen != tool.on_hand:
            raise StockError(
                f"The stock of {tool.name} changed since this page was opened."
            )
        reason = reason.strip()
        if not reason:
            raise StockError("Give a reason.")
        stock._require_int(quantity, "quantity", minimum=1)
        if not item.quantity:
            raise StockError(f"{tool.name} is written off")
        if checkout is not None:
            checkout = item.checkouts.filter(pk=checkout.pk, returned_at=None).first()
            if checkout is None:
                raise StockError(f"{tool.name}: that take-out is not open on this row")
        if tool.tracked_individually:
            checkout = item.checkouts.filter(returned_at=None).first()
            free = item.quantity
        elif checkout is not None:
            free = checkout.quantity
        else:
            free = item.quantity - stock.out_quantity(item.pk)
        if quantity > free:
            raise StockError(f"{tool.name}: only {free} can be written off from there")
        if checkout is not None:
            _close(a, checkout, quantity)
        stock.adjust(item, -quantity, reason=reason)
        amount = format_amount(quantity, tool.unit)
        # last: `adjust` sets its own
        a.summary = f"Wrote off {amount} of {tool.name}: {reason}"
