"""What the tool page and the Tools list show about maintenance jobs."""

from typing import Any

from django.db.models import Prefetch
from django.utils import timezone

from inventory.forms_tools import DoneForm, JobForm, SupplyFormSet
from inventory.labels import location_paths, unit_names
from inventory.models import MaintenanceLog, MaintenanceTask, PartType, TaskSupply
from inventory.units import format_amount


def badge(job: MaintenanceTask) -> dict[str, str]:
    if job.finished:
        return {"status": "ok", "icon": "circle-check", "text": "Finished"}
    if job.due_on is None:
        return {"status": "", "icon": "circle-dashed", "text": "No date"}
    late = (timezone.localdate() - job.due_on).days
    if not job.is_due or late < 0:
        text = f"Due {job.due_on:%-d %b %Y}"
        return {"status": "", "icon": "circle-dashed", "text": text}
    if late == 0:
        return {"status": "warn", "icon": "triangle-alert", "text": "Due today"}
    text = f"Overdue {late} day{'s' if late > 1 else ''}"
    return {"status": "error", "icon": "octagon-x", "text": text}


def _cadence(job: MaintenanceTask) -> str:
    if job.every_days:
        text = f"Every {job.every_days} day{'s' if job.every_days > 1 else ''}"
        return f"{text} · due {job.due_on:%-d %b %Y}" if job.due_on else text
    return "Once" if job.due_on else "When needed"


def _supply(supply: TaskSupply) -> dict[str, Any]:
    part = supply.part
    free = part.on_hand - part.reserved
    short = supply.quantity - free
    return {
        "part": part,
        "amount": format_amount(supply.quantity, part.unit),
        "short": format_amount(short, part.unit) if short > 0 else "",
        "available": format_amount(free, part.unit),
    }


def due_jobs(parts: list[PartType], codes: dict[int, str]) -> dict[int, list[dict]]:
    """Part id to its due jobs, oldest first, for the Tools list. `codes` marks the
    units that need their code to be told apart."""
    jobs = MaintenanceTask.objects.filter(
        stock_item__part_type__in=parts,
        stock_item__quantity__gt=0,
        finished=False,
        due_on__lte=timezone.localdate(),
    ).select_related("stock_item")
    due: dict[int, list[dict]] = {}
    for job in jobs.order_by("due_on", "name", "pk"):
        due.setdefault(job.stock_item.part_type_id, []).append(
            {
                "name": job.name
                + (f" [{code}]" if (code := codes.get(job.stock_item_id)) else ""),
                "badge": badge(job),
            }
        )
    return due


def maintenance(part: PartType, forms: dict[str, Any]) -> dict[str, Any] | None:
    """The jobs and history of an individually tracked tool; None for any other part.

    `forms` may hold a refused `job_form` with its `supply_formset`, or a refused
    `done_form` with its `done_job` id."""
    if not (part.is_tool and part.tracked_individually):
        return None
    stock_rows = part.stock_items.select_related("location").order_by("pk")
    rows = list(stock_rows)
    if not rows:
        return None
    paths = location_paths([item.location for item in rows])
    labels = unit_names(rows, paths)
    units = stock_rows.filter(quantity__gt=0)
    jobs = (
        MaintenanceTask.objects.filter(stock_item__part_type=part)
        .select_related("stock_item")
        .prefetch_related(
            Prefetch("supplies", TaskSupply.objects.select_related("part")), "logs"
        )
    )
    # Dated jobs first, earliest due first; finished ones last.
    ordered = sorted(
        jobs, key=lambda j: (j.finished, j.due_on is None, j.due_on or "", j.name, j.pk)
    )
    entries = []
    for job in ordered:
        form = None
        if job.stock_item.quantity and not job.finished:
            refused = forms.get("done_job") == job.pk
            form = forms["done_form"] if refused else DoneForm(job)
        entries.append(
            {
                "job": job,
                "badge": badge(job),
                "cadence": _cadence(job),
                "unit": labels[job.stock_item_id] if len(rows) > 1 else "",
                "supplies": [_supply(s) for s in job.supplies.all()],
                "form": form,
            }
        )
    history = MaintenanceLog.objects.filter(
        task__stock_item__part_type=part
    ).select_related("task")
    add_form = add_formset = None
    if units:
        add_form = forms.get("job_form") or JobForm(
            units=units, labels=labels, prefix="job"
        )
        add_formset = forms.get("supply_formset") or SupplyFormSet(prefix="supply")
    return {
        "jobs": entries,
        "history": [
            {
                "log": log,
                "unit": labels[log.task.stock_item_id] if len(rows) > 1 else "",
            }
            for log in history
        ],
        "add_form": add_form,
        "add_formset": add_formset,
    }
