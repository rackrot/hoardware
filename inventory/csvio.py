"""CSV import and export (PLAN S12).

Export: every text cell goes through `core.csvsafe.safe_cell` (via `_escape`, which keeps
the escaping invertible); numbers are formatted by
`inventory.units` and written as they are. Import: cells are data only (nothing is ever
evaluated), the file is validated as a whole by `plan_import` (no writes), and
`apply_import` re-plans inside one transaction and one audit action, then writes through
the catalog, locations and stock services, so it is all or nothing.

Photos are not part of any CSV (PLAN 2.7).
"""

import csv
import hashlib
import io
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace

from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Lower

from audit.context import actor, use_actor
from audit.recorder import audit_action
from core.csvsafe import _LEADING_BLANKS, _TRIGGERS, safe_cell
from inventory import attributes as attribute_rules
from inventory.models import (
    AttributeDefinition,
    Category,
    Location,
    PartType,
    StockItem,
)
from inventory.services import catalog, locations, stock
from inventory.services.locations import fold as _ci
from inventory.units import (
    MAX_QUANTITY,
    UNIT_ALIASES,
    UNITS,
    format_amount,
    format_quantity,
    parse_quantity,
    split_suffix,
)
from projects.models import ProjectLine

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20_000
MAX_CHANGES = 2000  # rows that create or update; bounds the one write transaction
MAX_COLUMNS = 100
MAX_CELL_CHARS = 10_000
MAX_ERRORS = 200  # per-row errors collected before the plan stops looking
PATH_SEPARATOR = ">"
DELIMITERS = ",;\t"

PARTS_COLUMNS = (
    "category",
    "name",
    "unit",
    "mark",
    "tracked_individually",
    "is_tool",
    "min_stock",
    "supplier_url",
    "price",
    "container",
    "container_size",
    "notes",
)
STOCK_COLUMNS = (
    "category",
    "part",
    "location_path",
    "quantity",
    "label",
    "code",
    "unit",  # what the amounts are written in; blank means the part's unit
    "full_amount",  # a tracked row's amount when full; blank means none
)
REQUIRED = {
    "parts": ("category", "name", "unit"),
    "stock": ("category", "part", "location_path", "quantity"),
}
KINDS = {"parts": PARTS_COLUMNS, "stock": STOCK_COLUMNS}

_TRUE = {"true", "1", "yes", "y"}
_FALSE = {"false", "0", "no", "n"}
_ATTR_PREFIX = "attr:"
_SLUG = re.compile(r"[-a-zA-Z0-9_]{1,50}")
_PRICE = re.compile(r"(\d{1,10})(?:\.(\d{1,6}))?")
_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_MICROS = 10**6


class ImportFileError(Exception):
    """The file cannot be read as CSV at all."""


@dataclass(frozen=True)
class RowResult:
    """One line of the preview. `line` 0 means the file as a whole."""

    line: int
    status: str  # create, update, unchanged, skip, error
    text: str


class ImportConflict(Exception):
    """The import was refused or aborted; nothing was written."""

    def __init__(self, errors: list[RowResult]) -> None:
        super().__init__("; ".join(f"line {e.line}: {e.text}" for e in errors[:3]))
        self.errors = errors


@dataclass
class PartOp:
    line: int
    category: str
    name: str
    part_id: int | None
    new_attributes: list[str]
    attributes: dict[str, str]  # full raw attribute dict handed to the service
    fields: dict[str, object]  # only what changes (update) or is stated (create)
    set_attributes: bool


@dataclass
class StockOp:
    line: int
    part_id: int
    quantity: int
    item_id: int | None  # a known code: set this row to `quantity`
    location: list[str]
    label: str
    # A new row's full amount; None with `default_full` takes the part's container size.
    full_amount: int | None = None
    default_full: bool = True


@dataclass
class ImportPlan:
    kind: str
    sha256: str
    rows: list[RowResult] = field(default_factory=list)
    ops: list[PartOp | StockOp] = field(default_factory=list)
    new_categories: set[str] = field(default_factory=set)
    new_attributes: set[tuple[str, str]] = field(default_factory=set)
    truncated: bool = False

    @property
    def errors(self) -> list[RowResult]:
        return [r for r in self.rows if r.status == "error"]

    @property
    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(("create", "update", "unchanged", "skip", "error"), 0)
        for row in self.rows:
            counts[row.status] += 1
        return counts

    @property
    def ok(self) -> bool:
        return bool(self.rows) and not self.errors

    @property
    def changes(self) -> int:
        counts = self.counts
        return counts["create"] + counts["update"]


# ---------------------------------------------------------------------------
# Export


def _is_escaped(text: str) -> bool:
    """True if a leading apostrophe on `text` is an escape (formula trigger follows)."""
    return text.startswith("'") and text.lstrip("'").lstrip(_LEADING_BLANKS).startswith(
        _TRIGGERS
    )


def _escape(value: str) -> str:
    """`safe_cell`, made invertible: text that already looks like an escaped cell gets one
    more apostrophe, so `_clean` on import removes exactly the one that was added."""
    text = safe_cell(value)
    return f"'{value}" if text == value and _is_escaped(value) else text


def _number_or_text(value: str) -> str:
    """A plain number is written as is (a leading minus is not a formula); text is escaped."""
    return value if _NUMBER.fullmatch(value) else _escape(value)


def format_price(micros: int) -> str:
    whole, fraction = divmod(micros, _MICROS)
    return f"{whole}.{fraction:06d}".rstrip("0") if fraction else str(whole)


def parse_price(text: str) -> int:
    match = _PRICE.fullmatch(text)
    if match is None:
        raise ValueError("price must be a plain decimal with at most 6 decimal places")
    micros = int(match[1]) * _MICROS + int((match[2] or "").ljust(6, "0"))
    if micros > MAX_QUANTITY:
        raise ValueError("price is too large")
    return micros


def _attribute_cell(defn: AttributeDefinition | None, value: object) -> str:
    if defn is None or value is None:
        return ""
    if defn.type == AttributeDefinition.Type.BOOL:
        return "true" if value is True else "false"
    text = str(value)
    if defn.type in (
        AttributeDefinition.Type.INTEGER,
        AttributeDefinition.Type.DECIMAL,
    ):
        return _number_or_text(text)
    return _escape(text)


def export_parts() -> Iterator[list[str]]:
    definitions = list(AttributeDefinition.objects.order_by("position", "id"))
    keys = list(dict.fromkeys(d.key for d in definitions))
    by_category: dict[int, dict[str, AttributeDefinition]] = {}
    for defn in definitions:
        by_category.setdefault(defn.category_id, {})[defn.key] = defn
    yield [*PARTS_COLUMNS, *(f"{_ATTR_PREFIX}{k}" for k in keys)]
    parts = PartType.objects.select_related("category").order_by(
        Lower("category__name"), Lower("name"), "id"
    )
    for part in parts.iterator(chunk_size=500):
        defs = by_category.get(part.category_id, {})
        yield [
            _escape(part.category.name),
            _escape(part.name),
            part.unit,
            part.mark,
            "true" if part.tracked_individually else "false",
            "true" if part.is_tool else "false",
            ""
            if part.min_stock is None
            else format_quantity(part.min_stock, part.unit),
            _escape(part.supplier_url or ""),
            "" if part.price_micros is None else format_price(part.price_micros),
            _escape(part.container),
            ""
            if part.container_size is None
            else format_quantity(part.container_size, part.unit),
            _escape(part.notes),
            *(_attribute_cell(defs.get(k), part.attributes.get(k)) for k in keys),
        ]


def _path_names() -> Callable[[Location], list[str]]:
    names = dict(Location.objects.values_list("id", "name"))
    return lambda loc: [names[int(i)] for i in loc.path.strip("/").split("/")]


def _format_path(names: list[str]) -> str:
    return f" {PATH_SEPARATOR} ".join(names)


def export_stock() -> Iterator[list[str]]:
    yield list(STOCK_COLUMNS)
    names_of = _path_names()
    items = StockItem.objects.select_related(
        "part_type__category", "location"
    ).order_by(
        Lower("part_type__category__name"),
        Lower("part_type__name"),
        "location__path",
        "id",
    )
    for item in items.iterator(chunk_size=500):
        part = item.part_type
        yield [
            _escape(part.category.name),
            _escape(part.name),
            _escape(_format_path(names_of(item.location))),
            format_quantity(item.quantity, part.unit),
            _escape(item.label),
            item.code,
            part.unit,
            ""
            if item.initial_quantity is None
            else format_quantity(item.initial_quantity, part.unit),
        ]


def export_locations() -> Iterator[list[str]]:
    yield ["location_path", "code"]
    names_of = _path_names()
    for loc in Location.objects.order_by("path", "id").iterator(chunk_size=500):
        yield [_escape(_format_path(names_of(loc))), loc.code]


def export_project_lines() -> Iterator[list[str]]:
    yield ["project", "status", "category", "part", "quantity", "reserved", "consumed"]
    lines = ProjectLine.objects.select_related(
        "project", "part_type__category"
    ).order_by("project__id", "id")
    for line in lines.iterator(chunk_size=500):
        part = line.part_type
        yield [
            _escape(line.project.name),
            line.project.status,
            _escape(part.category.name),
            _escape(part.name),
            format_quantity(line.quantity, part.unit),
            format_quantity(line.reserved, part.unit),
            format_quantity(line.consumed, part.unit),
        ]


# ---------------------------------------------------------------------------
# Reading the file


def _decode(data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise ImportFileError(
            f"The file is larger than {MAX_BYTES // 1024 // 1024} MB."
        )
    if b"\x00" in data:
        raise ImportFileError("The file contains NUL bytes and is not a CSV text file.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ImportFileError(
            f"The file is not valid UTF-8 (bad byte at offset {exc.start}). "
            "Save it as CSV UTF-8 and upload it again."
        ) from None
    if not text.strip():
        raise ImportFileError("The file is empty.")
    return text


def _delimiter(text: str) -> str:
    first = text.lstrip("\r\n").split("\n", 1)[0]
    best = max(DELIMITERS, key=lambda d: (first.count(d), d == ","))
    return best if first.count(best) else ","


def _header(raw: list[str], kind: str) -> list[str]:
    if len(raw) > MAX_COLUMNS:
        raise ImportFileError(f"The file has more than {MAX_COLUMNS} columns.")
    allowed = KINDS[kind]
    columns: list[str] = []
    for cell in raw:
        name = cell.strip()
        if name.lower().startswith(_ATTR_PREFIX):
            key = name[len(_ATTR_PREFIX) :].strip()
            if kind != "parts" or not _SLUG.fullmatch(key):
                raise ImportFileError(f"Invalid column {name!r}.")
            name = f"{_ATTR_PREFIX}{key}"
        else:
            name = name.lower()
            if name not in allowed:
                raise ImportFileError(f"Unknown column {cell.strip()!r}.")
        if name in columns:
            raise ImportFileError(f"Column {name!r} appears more than once.")
        columns.append(name)
    missing = [c for c in REQUIRED[kind] if c not in columns]
    if missing:
        raise ImportFileError(f"Missing required column(s): {', '.join(missing)}.")
    return columns


def _read(data: bytes, kind: str) -> tuple[list[str], list[tuple[int, list[str]]]]:
    """Header names and `(line number, cells)` per data row. Raises ImportFileError."""
    text = _decode(data)
    reader = csv.reader(
        io.StringIO(text, newline=""), delimiter=_delimiter(text), strict=True
    )
    columns: list[str] | None = None
    rows: list[tuple[int, list[str]]] = []
    previous = 0
    try:
        for cells in reader:
            start, previous = previous + 1, reader.line_num
            if not any(c.strip() for c in cells):
                continue
            if columns is None:
                columns = _header(cells, kind)
                continue
            if len(rows) >= MAX_ROWS:
                raise ImportFileError(f"The file has more than {MAX_ROWS} rows.")
            rows.append((start, cells))
    except csv.Error as exc:
        raise ImportFileError(f"Line {previous + 1}: {exc}.") from None
    if columns is None or not rows:
        raise ImportFileError("The file has no data rows.")
    return columns, rows


class _Row:
    """The cells of one row by column name; blank cells are "", absent columns None."""

    def __init__(self, columns: list[str], cells: list[str]) -> None:
        self.error: str | None = None
        if len(cells) != len(columns):
            self.error = f"expected {len(columns)} columns, found {len(cells)}"
        self.values = {c: self._clean(v) for c, v in zip(columns, cells, strict=False)}
        if any(len(v) > MAX_CELL_CHARS for v in self.values.values()):
            self.error = f"a cell is longer than {MAX_CELL_CHARS} characters"

    @staticmethod
    def _clean(cell: str) -> str:
        text = cell.strip()
        # Undo the apostrophe `_escape` added so exports round trip. No re-strip: the
        # unescaped text may legitimately start with blanks.
        return text[1:] if _is_escaped(text) else text

    def get(self, column: str) -> str | None:
        return self.values.get(column)

    def attributes(self) -> dict[str, str]:
        return {
            c[len(_ATTR_PREFIX) :]: v
            for c, v in self.values.items()
            if c.startswith(_ATTR_PREFIX)
        }


def _field_error(model: type[models.Model], name: str, value: str) -> str | None:
    """Run the model field's own validators (length, URL scheme)."""
    try:
        model._meta.get_field(name).clean(value, None)
    except ValidationError as exc:
        return f"{name}: {' '.join(exc.messages)}"
    return None


# ---------------------------------------------------------------------------
# Planning


@dataclass
class _Catalog:
    """Current database state a plan is checked against, read once per plan."""

    categories: dict[str, Category]
    parts: dict[tuple[int, str], PartType]
    stocked_parts: set[int]
    stored_keys: set[tuple[int, str]]  # (category id, attribute key) any part stores

    @classmethod
    def load(cls) -> _Catalog:
        categories = {
            _ci(c.name): c
            for c in Category.objects.prefetch_related("attribute_definitions")
        }
        parts = list(PartType.objects.all())
        return cls(
            categories,
            {(p.category_id, _ci(p.name)): p for p in parts},
            set(StockItem.objects.values_list("part_type_id", flat=True).distinct()),
            {(p.category_id, key) for p in parts for key in p.attributes},
        )

    def find_part(self, category: str, name: str) -> PartType | None:
        cat = self.categories.get(_ci(category))
        return self.parts.get((cat.pk, _ci(name))) if cat else None


def _flag(text: str) -> bool:
    if text.lower() in _TRUE:
        return True
    if text.lower() in _FALSE or not text:
        return False
    raise ValueError("must be true or false")


def _container_size(text: str, unit: str, current: int | None) -> int:
    if not (size := parse_quantity(text, unit, current=current)):
        raise ValueError("must be greater than zero")
    return size


def _mark(text: str) -> str:
    if (mark := text.lower()) and mark not in PartType.Mark.values:
        raise ValueError(f"must be one of {', '.join(PartType.Mark.values)}")
    return mark


def _visible_attributes(part: PartType, defs: dict[str, AttributeDefinition]) -> dict:
    return {k: v for k, v in part.attributes.items() if k in defs}


def _plan_part(
    plan: ImportPlan, row: _Row, line: int, db: _Catalog, seen: dict[tuple, int]
) -> tuple[str, str]:
    """Plan one parts.csv row. Returns `(status, text)`; raises ValueError for row errors."""
    problems: list[str] = []
    category_name, name = row.get("category"), row.get("name")
    for column, value, model in (
        ("category", category_name, Category),
        ("name", name, PartType),
    ):
        if not value:
            problems.append(f"{column} is required")
        elif message := _field_error(model, "name", value):
            problems.append(f"{column} {message}")
    unit = UNIT_ALIASES.get((row.get("unit") or "").lower())
    if unit is None:
        problems.append(f"unit must be one of {', '.join(UNITS)}")
    if problems:
        raise ValueError("; ".join(problems))

    key = (_ci(category_name), _ci(name))
    if key in seen:
        raise ValueError(f"duplicate of line {seen[key]} (same category and name)")
    seen[key] = line

    part = db.find_part(category_name, name)
    # The stored minimum a converted amount may be restating.
    minimum = part.min_stock if part is not None and part.unit == unit else None
    size = part.container_size if part is not None and part.unit == unit else None
    stated: dict[str, object] = {"unit": unit}
    for column, parse in (
        ("tracked_individually", _flag),
        ("is_tool", _flag),
        (
            "min_stock",
            lambda t: parse_quantity(t, unit, current=minimum) if t else None,
        ),
        ("container", str),
        (
            "container_size",
            lambda t: _container_size(t, unit, size) if t else None,
        ),
        ("supplier_url", lambda t: t or None),
        ("price", lambda t: parse_price(t) if t else None),
        ("notes", str),
        ("mark", _mark),
    ):
        text = row.get(column)
        if text is None:
            continue
        field_name = "price_micros" if column == "price" else column
        try:
            stated[field_name] = parse(text)
        except ValueError as exc:
            problems.append(f"{column}: {exc}")
    for column in ("supplier_url", "container"):
        if row.get(column) and (
            message := _field_error(PartType, column, row.get(column))
        ):
            problems.append(message)
    category = db.categories.get(_ci(category_name))
    defs = {d.key: d for d in category.attribute_definitions.all()} if category else {}
    cells = row.attributes()
    known = {k: v for k, v in cells.items() if k in defs}
    new_keys = [k for k, v in cells.items() if k not in defs and v]
    for k in new_keys:
        if category and (category.pk, k) in db.stored_keys:
            problems.append(
                f"attribute {k}: was removed from this category but parts still "
                "store a value for it"
            )
    raw = {**(_visible_attributes(part, defs) if part else {}), **known}
    cleaned: dict = {}
    if category:
        try:
            cleaned = attribute_rules.validate(category, raw, require=False)
        except ValidationError as exc:
            problems.extend(
                f"attribute {k}: {' '.join(msgs)}"
                for k, msgs in exc.message_dict.items()
            )
    if problems:
        raise ValueError("; ".join(problems))

    new_category = category is None and _ci(category_name) not in plan.new_categories
    if new_category:
        plan.new_categories.add(_ci(category_name))
    plan.new_attributes.update((_ci(category_name), k) for k in new_keys)
    attributes = {**raw, **{k: cells[k] for k in new_keys}}

    changes, set_attributes = {}, True
    if part is not None:
        changes = {f: v for f, v in stated.items() if getattr(part, f) != v}
        if ("unit" in changes or "tracked_individually" in changes) and (
            part.pk in db.stocked_parts
        ):
            raise ValueError("unit and tracking cannot change once stock exists")
        if "unit" in changes:
            try:
                catalog.check_unit_unused(part)
            except catalog.CatalogError as exc:
                raise ValueError(str(exc)) from None
    is_tool = stated.get("is_tool", part is not None and part.is_tool)
    tracked = stated.get(
        "tracked_individually", part is not None and part.tracked_individually
    )
    try:  # the service's rules, so the preview refuses what the import would
        if is_tool:
            catalog.check_tool(
                part or PartType(), unit=unit, tracked_individually=tracked
            )
        elif part is not None:
            catalog.check_no_jobs(part)
            catalog.check_nothing_out(part)
            catalog.check_no_kit(part)
        catalog.check_container(
            PartType(
                pk=part.pk if part else None,
                is_tool=is_tool,
                tracked_individually=tracked,
                container_size=stated.get(
                    "container_size", part.container_size if part else None
                ),
            )
        )
    except catalog.CatalogError as exc:
        raise ValueError(str(exc)) from None
    if part is not None:
        set_attributes = bool(new_keys) or cleaned != _visible_attributes(part, defs)
        if not changes and not set_attributes:
            return "unchanged", f"{name} already matches"
    # Only for rows that write: an untouched export must still import.
    if missing := [k for k, d in defs.items() if d.required and k not in cleaned]:
        raise ValueError("; ".join(f"attribute {k}: required" for k in missing))

    if part is None:
        plan.ops.append(
            PartOp(line, category_name, name, None, new_keys, attributes, stated, True)
        )
        return "create", f"New part {name} in {category_name}"
    plan.ops.append(
        PartOp(
            line, category_name, name, part.pk, new_keys, attributes, changes,
            set_attributes,
        )
    )  # fmt: skip
    touched = [*changes, *(["attributes"] if set_attributes else [])]
    return "update", f"Update {name}: {', '.join(touched)}"


def _split_path(text: str) -> list[str]:
    names = [n.strip() for n in text.split(PATH_SEPARATOR)]
    if not all(names):
        raise ValueError("location_path has an empty name")
    for name in names:
        if message := _field_error(Location, "name", name):
            raise ValueError(f"location_path {message}")
    return names


@dataclass
class _StockState:
    """Stock rows a stock.csv plan is checked against, updated as rows are planned."""

    items: dict[str, StockItem]  # rows named by a code in the file
    names_of: Callable[[Location], list[str]]
    lots: set[tuple[int, tuple[str, ...]]]  # (part id, folded path) with a bulk lot
    on_hand: dict[int, int]  # running on_hand per part
    children: dict[int | None, list[Location]]  # by parent id
    seen_codes: dict[str, int] = field(default_factory=dict)

    @classmethod
    def load(cls, db: _Catalog, codes: set[str]) -> _StockState:
        names_of = _path_names()
        lots = {
            (item.part_type_id, tuple(_ci(n) for n in names_of(item.location)))
            for item in StockItem.objects.filter(is_instance=False).select_related(
                "location"
            )
        }
        items = {
            i.code: i
            for i in StockItem.objects.filter(code__in=codes).select_related("location")
        }
        on_hand = {p.pk: p.on_hand for p in db.parts.values()}
        children: dict[int | None, list[Location]] = {}
        for loc in Location.objects.order_by("pk"):
            children.setdefault(loc.parent_id, []).append(loc)
        return cls(items, names_of, lots, on_hand, children)

    def check_depth(self, path: list[str]) -> None:
        """Refuse in the preview what `locations.ensure_path` would refuse on confirm."""
        parent, found = locations.match_path(
            path, lambda p: self.children.get(p.pk if p else None, [])
        )
        try:
            locations.check_room(parent, len(path) - found)
        except catalog.InvalidMove as exc:
            raise ValueError(f"location_path: {exc}") from None


def _plan_stock(
    plan: ImportPlan, row: _Row, line: int, db: _Catalog, state: _StockState
) -> tuple[str, str]:
    for column in REQUIRED["stock"]:
        if not row.get(column):
            raise ValueError(f"{column} is required")
    part = db.find_part(row.get("category"), row.get("part"))
    if part is None:
        raise ValueError(
            f"no part {row.get('part')!r} in category {row.get('category')!r} "
            "(import parts first)"
        )
    problems: list[str] = []
    code = row.get("code") or ""
    item = state.items.get(code)
    full_text = row.get("full_amount")  # None: no column; "": no full amount
    typed = None
    # A unit written after a number wins, so the column is read only if one has none.
    if (text := row.get("unit")) and any(
        t and not split_suffix(t)[1] for t in (row.get("quantity"), full_text)
    ):
        typed = UNIT_ALIASES.get(text.lower())
        if typed is None:
            problems.append(f"unit must be one of {', '.join(UNITS)}")
    amounts: dict[str, int] = {}
    for column, current in (
        ("quantity", item.quantity if item else None),
        ("full_amount", item.initial_quantity if item else None),
    ):
        if not row.get(column):
            continue
        try:
            amounts[column] = parse_quantity(
                row.get(column), part.unit, typed_unit=typed, current=current
            )
        except ValueError as exc:
            problems.append(f"{column}: {exc}")
    quantity, full = amounts.get("quantity", 0), amounts.get("full_amount")
    if full_text and not part.tracked_individually:
        problems.append("full_amount only applies to tracked parts")
    try:
        path = _split_path(row.get("location_path"))
    except ValueError as exc:
        path = []
        problems.append(str(exc))
    if len(code) > 20:
        problems.append("code is too long")
    if code:
        if code in state.seen_codes:
            problems.append(
                f"code {code} already used on line {state.seen_codes[code]}"
            )
        state.seen_codes[code] = line
    if problems:
        raise ValueError("; ".join(problems))

    if item is None:
        if quantity == 0:
            return "skip", "Quantity 0 and no existing row: nothing to add"
        lot = (part.pk, tuple(_ci(n) for n in path))
        if part.is_tool and part.tracked_individually and quantity > 1:
            raise ValueError("each individually tracked tool is its own row of 1")
        if not part.tracked_individually:
            # A codeless row would be added onto the lot, and re-importing the file would
            # add it again, so only a brand new lot is allowed.
            if lot in state.lots:
                raise ValueError(
                    "this part already has stock at that location (or earlier in this "
                    "file): add the code column from an export, or adjust stock in the UI"
                )
            state.lots.add(lot)
        state.check_depth(path)
        size = part.container_size
        holds = size if full_text is None else full
        if size is not None and holds is not None and quantity > holds:
            raise ValueError(
                f"{format_amount(quantity, part.unit)} is more than a full one holds "
                f"({format_amount(holds, part.unit)})"
            )
        state.on_hand[part.pk] += quantity
        plan.ops.append(
            StockOp(
                line,
                part.pk,
                quantity,
                None,
                path,
                row.get("label") or "",
                full,
                full_text is None,
            )
        )
        note = " (code not found: a new code is assigned)" if code else ""
        return "create", f"Add {format_amount(quantity, part.unit)}{note}"
    if item.part_type_id != part.pk:
        raise ValueError(f"code {code} belongs to a different part")
    if [_ci(n) for n in state.names_of(item.location)] != [_ci(n) for n in path]:
        raise ValueError(f"code {code} is stored in a different location")
    if full is not None and full != item.initial_quantity:
        raise ValueError(f"code {code}: full_amount differs from the stored one")
    if item.quantity == quantity:
        return "unchanged", f"{format_quantity(quantity, part.unit)} already recorded"
    if part.is_tool and part.tracked_individually and quantity > 1:
        raise ValueError("each individually tracked tool is its own row of 1")
    try:
        stock.check_not_overfull(part, item, quantity)
        if quantity < item.quantity:
            stock.check_not_out(item, quantity)
    except stock.StockError as exc:
        raise ValueError(str(exc)) from None
    remaining = state.on_hand[part.pk] - item.quantity + quantity
    if quantity < item.quantity and remaining < part.reserved:
        raise ValueError(
            f"would leave {format_amount(remaining, part.unit)} of "
            f"{part.name}, below the {format_quantity(part.reserved, part.unit)} "
            "reserved by projects"
        )
    state.on_hand[part.pk] = remaining
    plan.ops.append(StockOp(line, part.pk, quantity, item.pk, path, ""))
    return (
        "update",
        f"Set from {format_quantity(item.quantity, part.unit)} "
        f"to {format_amount(quantity, part.unit)}",
    )


def plan_import(data: bytes, kind: str) -> ImportPlan:
    """Parse and validate `data` against the current database. Writes nothing."""
    if kind not in KINDS:
        raise ValueError(f"unknown import kind {kind!r}")
    plan = ImportPlan(kind, hashlib.sha256(data).hexdigest())
    try:
        columns, rows = _read(data, kind)
    except ImportFileError as exc:
        plan.rows.append(RowResult(0, "error", str(exc)))
        return plan

    db = _Catalog.load()
    seen: dict = {}
    state: _StockState | None = None
    if kind == "stock":
        codes = {_Row(columns, cells).get("code") or "" for _, cells in rows} - {""}
        state = _StockState.load(db, codes)

    for line, cells in rows:
        row = _Row(columns, cells)
        try:
            if row.error:
                raise ValueError(row.error)
            if kind == "parts":
                status, text = _plan_part(plan, row, line, db, seen)
            else:
                status, text = _plan_stock(plan, row, line, db, state)
        except ValueError as exc:
            status, text = "error", str(exc)
        plan.rows.append(RowResult(line, status, text))
        if len(plan.errors) >= MAX_ERRORS:
            plan.truncated = True
            break
    if not plan.errors and plan.changes > MAX_CHANGES:
        changes = plan.changes
        plan = ImportPlan(kind, plan.sha256)
        plan.rows.append(
            RowResult(
                0,
                "error",
                f"too many changes in one file ({changes}, max {MAX_CHANGES}): "
                "split the file",
            )
        )
    return plan


# ---------------------------------------------------------------------------
# Applying


def _apply_part(op: PartOp) -> None:
    category = Category.objects.filter(name__iexact=op.category).first()
    if category is None:
        category = catalog.create_category(op.category)
    for key in op.new_attributes:
        if not category.attribute_definitions.filter(key=key).exists():
            catalog.add_attribute(category, key, key, AttributeDefinition.Type.TEXT)
    if op.part_id is None:
        catalog.create_part_type(
            category,
            op.name,
            op.fields["unit"],
            op.attributes,
            tracked_individually=op.fields.get("tracked_individually", False),
            is_tool=op.fields.get("is_tool", False),
            min_stock=op.fields.get("min_stock"),
            container=op.fields.get("container", ""),
            container_size=op.fields.get("container_size"),
            supplier_url=op.fields.get("supplier_url"),
            price_micros=op.fields.get("price_micros"),
            notes=op.fields.get("notes", ""),
            mark=op.fields.get("mark", ""),
        )
        return
    changes = dict(op.fields)
    if op.set_attributes:
        changes["attributes"] = op.attributes
    part = PartType.objects.get(pk=op.part_id)
    if "unit" in changes:  # an import never converts: what it omits keeps its number
        changes = {
            "min_stock": part.min_stock,
            "container_size": part.container_size,
            "price_micros": part.price_micros,
        } | changes
    catalog.update_part_type(part, **changes)


def _apply_stock(op: StockOp) -> None:
    if op.item_id is not None:
        item = StockItem.objects.get(pk=op.item_id)
        stock.set_quantity(item, op.quantity, reason="CSV import")
        return
    location = locations.ensure_path(op.location)
    stock.receive(
        PartType.objects.get(pk=op.part_id),
        location,
        op.quantity,
        label=op.label,
        initial_quantity=op.full_amount,
        use_container_size=op.default_full,
    )


_APPLY = {"parts": _apply_part, "stock": _apply_stock}
_ROW_ERRORS = (
    catalog.CatalogError,
    stock.StockError,
    ValidationError,
    IntegrityError,
    ValueError,
)


def apply_import(data: bytes, kind: str, *, expected_sha256: str) -> ImportPlan:
    """Apply `data` in one transaction and one audit action (source "import", or "mcp").

    The file must be the one that was previewed (`expected_sha256`). It is planned again
    inside the transaction, so a preview that went stale because the data changed is
    refused. Raises `ImportConflict` and writes nothing on any error.
    """
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ImportConflict(
            [RowResult(0, "error", "The file changed after the preview.")]
        )
    with transaction.atomic():
        plan = plan_import(data, kind)
        if not plan.ok:
            raise ImportConflict(plan.errors)
        counts = plan.counts
        summary = f"CSV import of {kind}: {counts['create']} created, {counts['update']} updated"
        # An MCP caller stays "mcp", so its imports are listed with its other writes.
        importer = actor()
        if importer.source != "mcp":
            importer = replace(importer, source="import")
        with (
            use_actor(importer),
            audit_action("import", summary) as a,
        ):
            a.require_write()
            for op in plan.ops:
                try:
                    _APPLY[kind](op)
                except _ROW_ERRORS as exc:
                    message = (
                        " ".join(exc.messages)
                        if isinstance(exc, ValidationError)
                        else str(exc) or type(exc).__name__
                    )
                    raise ImportConflict(
                        [RowResult(op.line, "error", message)]
                    ) from exc
            a.summary = summary  # each write joined this action and set its own
    return plan
