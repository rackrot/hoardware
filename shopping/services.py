"""Computed shopping list (PLAN 2.5). Nothing is stored; two queries however many parts."""

from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import F, Q

from inventory.models import PartType
from inventory.units import SCALE, format_quantity
from projects.models import Project, ProjectLine


@dataclass(frozen=True)
class Reason:
    """Why a part is listed: a project's unheld need, or the minimum-stock top-up
    (`project is None`)."""

    project: Project | None
    amount: int  # base units
    unit: str

    @property
    def amount_display(self) -> str:
        return format_quantity(self.amount, self.unit)


@dataclass
class ShoppingRow:
    part: PartType
    to_buy: int  # base units
    reasons: list[Reason] = field(default_factory=list)

    @property
    def supplier_url(self) -> str | None:
        return self.part.supplier_url

    @property
    def to_buy_display(self) -> str:
        return format_quantity(self.to_buy, self.part.unit)

    @property
    def estimated_cost_micros(self) -> int | None:
        """`price_micros` is per display unit, so scale the base-unit amount down."""
        if self.part.price_micros is None:
            return None
        return self.to_buy * self.part.price_micros // SCALE[self.part.unit]

    @property
    def estimated_cost_display(self) -> str | None:
        cost = self.estimated_cost_micros
        return None if cost is None else format_micros(cost)


def format_micros(micros: int) -> str:
    return f"{Decimal(micros) / 1_000_000:.2f}"


def total_cost_micros(rows: list[ShoppingRow]) -> int:
    return sum(c for row in rows if (c := row.estimated_cost_micros) is not None)


def build(project: Project | None = None) -> list[ShoppingRow]:
    """Parts to buy, ordered by category then name.

    `to_buy = max(0, demand + min_stock - available)`, where demand sums each open
    (planned/active) line's `quantity - consumed - reserved` (its own hold is already out of
    `available`, so it is not counted twice). With `project`, only that project's demand
    counts and the minimum is omitted.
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

    wanted = Q(pk__in=demand)
    if project is None:
        wanted |= Q(min_stock__gt=F("on_hand") - F("reserved"))
    parts = (
        PartType.objects.select_related("category")
        .filter(wanted)
        .order_by("category__name", "name", "id")
    )

    rows = []
    for part in parts:
        available = part.on_hand - part.reserved
        by_project = demand.get(part.pk, {})
        need = sum(by_project.values())
        minimum = (part.min_stock or 0) if project is None else 0
        to_buy = max(0, need + minimum - available)
        if not to_buy:
            continue
        reasons = [
            Reason(projects[pid], amount, part.unit)
            for pid, amount in by_project.items()
        ]
        top_up = to_buy - max(
            0, need - available
        )  # the part of to_buy owed to the minimum
        if top_up > 0:
            reasons.append(Reason(None, top_up, part.unit))
        rows.append(ShoppingRow(part, to_buy, reasons))
    return rows
