"""Computed shopping list (PLAN 2.5). Only the shared ticks are stored; three queries
however many parts."""

from dataclasses import dataclass, field
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db.models import F, Q
from django.db.models.functions import Lower

from audit.context import actor
from inventory.models import MaintenanceTask, PartType, TaskSupply
from inventory.units import SCALE, format_amount, format_quantity
from projects.models import Project, ProjectLine
from shopping.models import ShoppingTick


@dataclass(frozen=True)
class Reason:
    """Why a part is listed: a project's unheld need, a maintenance job that cannot be
    done with what is available (`job`), or the minimum-stock top-up (neither)."""

    project: Project | None
    amount: int  # base units
    unit: str
    job: MaintenanceTask | None = None

    @property
    def amount_display(self) -> str:
        return format_amount(self.amount, self.unit)


@dataclass
class ShoppingRow:
    part: PartType
    to_buy: int  # base units
    in_stock: int  # on_hand
    available: int  # on_hand - reserved
    reasons: list[Reason] = field(default_factory=list)

    @property
    def ticked(self) -> bool:
        tick = getattr(self.part, "shopping_tick", None)
        return tick is not None and self.to_buy <= tick.amount

    @property
    def supplier_url(self) -> str | None:
        """Only http(s) links are offered, whatever is stored."""
        url = self.part.supplier_url
        return url if url and url.lower().startswith(("http://", "https://")) else None

    @property
    def in_stock_display(self) -> str:
        return format_amount(self.in_stock, self.part.unit)

    @property
    def available_display(self) -> str:
        return format_amount(self.available, self.part.unit)

    @property
    def to_buy_display(self) -> str:
        return format_quantity(self.to_buy, self.part.unit)

    @property
    def containers(self) -> int | None:
        """Whole containers that cover `to_buy`; None for a part not bought in them."""
        size = self.part.container_size
        return None if size is None else -(-self.to_buy // size)

    @property
    def containers_display(self) -> str | None:
        """E.g. "2 bottles (48 fl oz)"."""
        count = self.containers
        if count is None:
            return None
        total = format_amount(count * self.part.container_size, self.part.unit)
        return f"{count} {self.part.container_word(count)} ({total})"

    @property
    def estimated_cost_micros(self) -> int | None:
        """`price_micros` is per display unit, so scale the base-unit amount down.
        Containers are bought whole."""
        if self.part.price_micros is None:
            return None
        size = self.part.container_size
        amount = self.to_buy if size is None else self.containers * size
        return amount * self.part.price_micros // SCALE[self.part.unit]

    @property
    def estimated_cost_display(self) -> str | None:
        cost = self.estimated_cost_micros
        return None if cost is None else format_micros(cost)


def format_micros(micros: int) -> str:
    return f"{Decimal(micros) / 1_000_000:.2f}"


def total_cost_micros(rows: list[ShoppingRow]) -> int:
    return sum(c for row in rows if (c := row.estimated_cost_micros) is not None)


def set_tick(part: PartType, amount: int, *, ticked: bool) -> None:
    """Tick or untick a part for everyone. `amount` is the to-buy figure that was ticked,
    stored no higher than the current one; a part not on the list cannot be ticked."""
    if actor().read_only:
        raise PermissionDenied("This session is read-only.")
    if ticked:
        to_buy = next((r.to_buy for r in build() if r.part.pk == part.pk), None)
        if to_buy is not None:
            ShoppingTick.objects.update_or_create(
                part=part, defaults={"amount": min(amount, to_buy)}
            )
    else:
        ShoppingTick.objects.filter(part=part).delete()


def build(project: Project | None = None) -> list[ShoppingRow]:
    """Parts to buy, ordered by category then name.

    `to_buy = max(0, demand + min_stock - available)`, where demand sums each open
    (planned/active) line's `quantity - consumed - reserved` (its own hold is already out of
    `available`, so it is not counted twice). A part is also topped up to the largest
    amount one maintenance job uses (not the sum of the jobs). With `project`, only that
    project's demand counts; the minimum and the jobs are omitted.
    """
    lines = ProjectLine.objects.filter(
        project__status__in=[Project.Status.PLANNED, Project.Status.ACTIVE]
    )
    if project is not None:
        lines = lines.filter(project=project)
    lines = lines.annotate(unheld=F("quantity") - F("consumed") - F("reserved")).filter(
        unheld__gt=0
    )
    demand: dict[int, dict[int, int]] = {}  # part id -> project id -> unheld need
    projects: dict[int, Project] = {}
    for line in lines.select_related("project").order_by("project__name", "project_id"):
        projects[line.project_id] = line.project
        demand.setdefault(line.part_type_id, {})[line.project_id] = line.unheld

    largest: dict[int, TaskSupply] = {}  # part id -> the biggest job's supply line
    wanted = Q(pk__in=demand)
    if project is None:
        for supply in (
            TaskSupply.objects.filter(
                task__finished=False, task__stock_item__quantity__gt=0
            )
            .select_related("task__stock_item__part_type")
            .order_by("-quantity", Lower("task__name"), "task_id")
        ):
            largest.setdefault(supply.part_id, supply)
        wanted |= Q(min_stock__gt=F("on_hand") - F("reserved")) | Q(pk__in=largest)
    parts = (
        PartType.objects.select_related("category", "shopping_tick")
        .filter(wanted)
        .order_by(Lower("category__name"), Lower("name"), "id")
    )

    rows = []
    for part in parts:
        available = part.on_hand - part.reserved
        by_project = demand.get(part.pk, {})
        need = sum(by_project.values())
        minimum = (part.min_stock or 0) if project is None else 0
        supply = largest.get(part.pk)
        job_short = max(0, supply.quantity - available) if supply else 0
        to_buy = max(0, need + minimum - available, job_short)
        if not to_buy:
            continue
        reasons = [
            Reason(projects[pid], amount, part.unit)
            for pid, amount in by_project.items()
        ]
        if job_short:
            reasons.append(Reason(None, supply.quantity, part.unit, supply.task))
        if minimum > 0:  # listed whenever there is one: it raises what to buy
            reasons.append(Reason(None, minimum, part.unit))
        rows.append(ShoppingRow(part, to_buy, part.on_hand, available, reasons))
    return rows
