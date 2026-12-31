"""Catalog write tools: edit, move and delete what the web pages can, over the audited
services."""

from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from audit.models import AuditEvent
from inventory.models import (
    AttributeDefinition,
    Category,
    Location,
    MaintenanceTask,
    PartType,
    StockItem,
)
from inventory.services import catalog, stock, tools
from inventory.services import locations as location_service
from inventory.units import UNITS, format_quantity
from inventory.views_catalog import unit_change_rows
from mcp_endpoint.tools.common import (
    Id,
    Quantity,
    RequestId,
    clean_name,
    get_row,
    once,
    parse_qty,
    tool,
)
from mcp_endpoint.tools.read import location_dicts
from mcp_endpoint.tools.write import (
    ContainerName,
    Mark,
    Notes,
    PartName,
    SupplierUrl,
    _part_result,
    check_attribute_text,
    price_micros,
    supplier_link,
)

CategoryName = Annotated[str, Field(max_length=100)]


@tool(write=True)
def update_part(
    part_id: Id,
    name: PartName | None = None,
    notes: Notes | None = None,
    supplier_url: SupplierUrl | None = None,
    price_per_unit: Quantity | None = None,
    min_stock: Quantity | None = None,
    mark: Mark | None = None,
    attributes: dict[str, Any] | None = None,
    unit: Literal[tuple(UNITS)] | None = None,
    container: ContainerName | None = None,
    container_size: Quantity | None = None,
    is_tool: bool | None = None,
    tracked_individually: bool | None = None,
    confirm_unit_change: str | None = None,
) -> dict:
    """Edit an existing part type (rename, notes, price, minimum, unit...). Writes data.

    Only the fields you send change; an omitted one stays as it is. Send "" to clear
    `notes`, `supplier_url`, `price_per_unit`, `min_stock`, `mark`, `container` or
    `container_size`. `attributes` is merged into the stored ones (keys from
    list_categories); null removes a key.

    Changing `unit` to another of the same kind (m to ft, g to kg) converts every stored
    amount: the first call changes NOTHING and returns `converted` (each figure now and
    after) with a `confirm_unit_change` token. Show the user, then repeat the same call
    with that token. `min_stock`, `container_size` and `price_per_unit` sent with a unit
    are in the new unit. Any other unit change is only allowed on a part with no stock,
    project line or job, and keeps the numbers as they read. To change stock use
    adjust_stock.
    """
    part = get_row(PartType, part_id, "part")
    new_unit = unit or part.unit
    converting = catalog.converts(part, new_unit)
    if confirm_unit_change is not None and not converting:
        # A replayed confirmation would overwrite what changed since it was applied.
        raise ToolError("No unit change is waiting to be confirmed; nothing changed.")
    fields: dict[str, Any] = {
        key: value
        for key, value in (
            ("unit", unit),
            ("mark", mark),
            ("is_tool", is_tool),
            ("tracked_individually", tracked_individually),
        )
        if value is not None
    }
    if name is not None:
        fields["name"] = clean_name(name)
    for key, value in (("notes", notes), ("container", container)):
        if value is not None:
            fields[key] = value.strip()
    if supplier_url is not None:
        fields["supplier_url"] = supplier_link(supplier_url)
    if price_per_unit is not None:
        fields["price_micros"] = price_micros(price_per_unit)
    for key, value in (("min_stock", min_stock), ("container_size", container_size)):
        old = getattr(part, key)
        if value is not None:
            if not str(value).strip():
                fields[key] = None
                continue
            current = old if new_unit == part.unit else None
            fields[key] = parse_qty(value, new_unit, key, current=current)
            if key == "container_size" and fields[key] == 0:
                raise ToolError("container_size must be greater than zero.")
        elif new_unit != part.unit and not converting and old is not None:
            # As on the web form: the number stays, read in the new unit.
            shown = format_quantity(old, part.unit)
            fields[key] = parse_qty(shown, new_unit, key)
    if attributes is not None:
        check_attribute_text(part.category, attributes)
        visible = {d.key for d in part.category.attribute_definitions.all()}
        kept = {k: v for k, v in part.attributes.items() if k in visible}
        fields["attributes"] = kept | attributes
    if converting:
        stated = ("min_stock", "container_size", "price_micros")
        change = catalog.plan_unit_change(
            part, new_unit, **{k: fields[k] for k in stated if k in fields}
        )
        if confirm_unit_change != change.token:
            container_name = fields.get("container", part.container)
            return {
                "changed": False,
                "confirm_unit_change": change.token,
                "converted": [
                    {"what": what, "now": now, "after": after}
                    for what, now, after in unit_change_rows(
                        part, change, container_name
                    )
                ],
            }
    catalog.update_part_type(part, **fields)
    return _part_result(part.pk, detail=True)


@tool(write=True)
def save_category(
    category_id: Id | None = None,
    name: CategoryName | None = None,
    description: str | None = None,
) -> dict:
    """Create a part category, or rename or describe one. Writes data.

    Without `category_id` a category is created and `name` is required. With it, only
    the fields you send change. Its attributes are set with save_attribute.
    """
    name = None if name is None else clean_name(name)
    description = None if description is None else description.strip()
    if category_id is not None:
        category = catalog.update_category(
            get_row(Category, category_id, "category"), name, description
        )
    elif name is None:
        raise ToolError("Give name to create a category.")
    else:
        category = catalog.create_category(name, description or "")
    return {
        "id": category.pk,
        "name": category.name,
        "description": category.description,
    }


@tool(write=True)
def save_attribute(
    attribute_id: Id | None = None,
    category_id: Id | None = None,
    key: Annotated[str, Field(max_length=50)] | None = None,
    label: Annotated[str, Field(max_length=100)] | None = None,
    type: Literal[tuple(AttributeDefinition.Type.values)] | None = None,  # noqa: A002
    choices: list[str] | None = None,
    required: bool | None = None,
) -> dict:
    """Add an attribute to a category, or edit one. Writes data.

    To add, give `category_id`, `key` (letters, digits, - _; fixed once created),
    `label` and `type`. To edit, give `attribute_id` (see list_categories) and only the
    fields to change. `choices` is the whole list, for type "choice" only. `type` is
    locked, and a choice cannot be removed, while a part stores a value for it.
    """
    label = None if label is None else label.strip()
    if choices is not None:
        if any(len(c.splitlines()) > 1 for c in choices):
            raise ToolError("A choice is a single line.")
        choices = [c.strip() for c in choices if c.strip()]
    if attribute_id is not None:
        if category_id is not None or key is not None:
            raise ToolError("category_id and key cannot be changed.")
        definition = catalog.update_attribute(
            get_row(AttributeDefinition, attribute_id, "attribute"),
            label=label,
            choices=choices,
            required=required,
            type=type,
        )
    else:
        if category_id is None or key is None or label is None or type is None:
            raise ToolError(
                "To add an attribute give category_id, key, label and type."
            )
        definition = catalog.add_attribute(
            get_row(Category, category_id, "category"),
            key.strip(),
            label,
            type,
            choices,
            bool(required),
        )
    return {
        "id": definition.pk,
        "category_id": definition.category_id,
        "key": definition.key,
        "label": definition.label,
        "type": definition.type,
        "choices": definition.choices,
        "required": definition.required,
    }


@tool(write=True)
def save_location(
    location_id: Id | None = None,
    name: Annotated[str, Field(max_length=100)] | None = None,
    parent_id: Id | None = None,
    top_level: bool = False,
) -> dict:
    """Create a storage location, or rename or move one. Writes data.

    Without `location_id` a location is created: `name` is required, inside `parent_id`
    or else at the top level. With it, `name` renames it, `parent_id` moves it (and
    everything in it) under that location and `top_level` true moves it out to the top.
    """
    if parent_id is not None and top_level:
        raise ToolError("Give parent_id or top_level, not both.")
    name = None if name is None else clean_name(name)
    parent = None if parent_id is None else get_row(Location, parent_id, "location")
    if location_id is None:
        if name is None:
            raise ToolError("Give name to create a location.")
        location = location_service.create_location(name, parent)
    else:
        location = get_row(Location, location_id, "location")
        if parent is not None or top_level:
            location = location_service.move_location(location, parent, name)
        elif name is not None:
            location = location_service.rename_location(location, name)
        else:
            raise ToolError("Give name, parent_id or top_level.")
    return location_dicts([location])[0]


def _moved(event: AuditEvent, arguments: dict) -> dict:
    source = str(arguments["stock_item_id"])
    item = StockItem.objects.get(pk=source)
    state = _part_result(int(item.part_type_id))
    # Undone, perhaps redone since: the part's stock shows where it is, so name no row.
    if event.undone_at is not None:
        return state
    changed = event.changes.filter(model="inventory.StockItem")
    ids = [c.object_id for c in changed if c.object_id != source]
    return {"stock_item_id": int(ids[0] if ids else source), **state}


@tool(write=True)
@once(_moved)
def move_stock(
    stock_item_id: Id,
    location_id: Id,
    quantity: Quantity | None = None,
    request_id: RequestId = None,
) -> dict:
    """Move stock to another location. Writes data; on-hand stock is unchanged.

    `stock_item_id` comes from get_part or search_tools. A lot moves `quantity` (decimal
    text in the part's unit; all of it when omitted) and joins the lot already there; a
    tracked item such as a spool or a tool moves whole. Returns the part with its stock;
    `stock_item_id` is the row now holding what was moved.
    """
    item = get_row(StockItem, stock_item_id, "stock item")
    location = get_row(Location, location_id, "location")
    amount = (
        None
        if quantity is None
        else parse_qty(quantity, item.part_type.unit, "quantity", current=item.quantity)
    )
    moved = stock.move(item, location, amount)
    return {"stock_item_id": moved.pk, **_part_result(item.part_type_id)}


_DELETE = {
    "part": (PartType, catalog.delete_part_type),
    "category": (Category, catalog.delete_category),
    "attribute": (AttributeDefinition, catalog.delete_attribute),
    "location": (Location, location_service.delete_location),
    "job": (MaintenanceTask, tools.delete_job),
}


@tool(write=True)
def delete(
    kind: Literal["part", "category", "attribute", "location", "job"],
    id: Id,  # noqa: A002
) -> dict:
    """Delete one part type, category, attribute, location or maintenance job by id.
    Writes data; only a person can undo it, in the web audit log.

    Refused while the row is in use: a part with stock rows, photos, a project line or a
    job supply; a category with parts; a location with child locations or stock rows
    (empty ones count). Deleting a job also deletes its history. Ask the user first.
    """
    model, service = _DELETE[kind]
    service(get_row(model, id, kind))
    return {"deleted": kind, "id": id}
