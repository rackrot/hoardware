"""Audited writes for maintenance jobs on tools.

Every function runs in its own transaction, refuses a read-only actor first and re-reads
the rows it works on. Rows are recorded one by one, never through a cascade, so undo gets
every one of them back. Refusals raise `StockError`.
"""

import datetime
from collections.abc import Iterable

from django.db import transaction
from django.db.models.functions import Lower
from django.utils import timezone

from audit.recorder import audit_action
from inventory.models import (
    MaintenanceLog,
    MaintenanceTask,
    PartType,
    StockItem,
    TaskSupply,
)
from inventory.services import stock
from inventory.services.stock import StockError
from inventory.units import format_amount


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
