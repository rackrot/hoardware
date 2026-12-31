"""Project, shopping list and label code tools, over the same services as the web pages."""

from typing import Annotated

from django.db import transaction
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from audit.recorder import audit_action
from inventory.labels import find_by_code as resolve_code
from inventory.labels import is_valid_code
from inventory.models import Location, PartType
from inventory.units import MAX_TOTAL
from mcp_endpoint.serializers import part_dict, stock_item_dict
from mcp_endpoint.tools.common import Id, clean_name, get_row, parse_qty, tool
from mcp_endpoint.tools.read import location_dicts, project_detail
from mcp_endpoint.tools.write import BomLine, PartIds, PartName, _bom_parts
from projects.models import Project, ProjectLine
from projects.services import projects as project_service
from shopping import services as shopping


@tool(write=True)
def update_project(
    project_id: Id, name: PartName | None = None, description: str | None = None
) -> dict:
    """Rename a project or change its description. Writes data; stock is unchanged.

    Only the fields you send change; send "" to clear `description`. Works in any status.
    Use set_project_lines for the bill of materials and set_project_status for status.
    """
    project = get_row(Project, project_id, "project")
    project = project_service.update_project(
        project,
        None if name is None else clean_name(name),
        None if description is None else description.strip(),
    )
    return project_detail(project)


@tool(write=True)
def set_project_lines(
    project_id: Id,
    lines: Annotated[list[BomLine], Field(max_length=200)] | None = None,
    remove_part_ids: PartIds = None,
) -> dict:
    """Edit the bill of materials of a planned or active project. Writes data; on-hand
    stock is unchanged.

    Each of `lines` ({part_id, quantity}) adds that part or sets its line to `quantity`
    (the total needed, not a change), in the part's unit or with another unit of the same
    kind ("6 in"). `remove_part_ids` drops those lines. Lines you name in neither stay as
    they are. A lower or removed line releases the stock it no longer needs; it cannot go
    below what is already consumed. All or nothing, one audit event. Returns the updated
    project.
    """
    project = get_row(Project, project_id, "project")
    lines = lines or []
    part_ids = [line.part_id for line in lines]
    if len(set(part_ids)) != len(part_ids):
        raise ToolError("A part can appear only once in lines.")
    if set(part_ids) & set(remove_part_ids or []):
        raise ToolError("A part cannot be in both lines and remove_part_ids.")
    parts = PartType.objects.in_bulk(part_ids)
    current = dict(
        ProjectLine.objects.filter(project=project).values_list(
            "part_type_id", "quantity"
        )
    )
    wanted = []
    for line in lines:
        part = parts.get(line.part_id)
        if part is None:
            raise ToolError(f"No part with id {line.part_id}.")
        name = f"quantity of part {part.pk}"
        amount = parse_qty(line.quantity, part.unit, name, current=current.get(part.pk))
        wanted.append((part, amount))
    removed = _bom_parts(project, remove_part_ids or [])
    with transaction.atomic(), audit_action("project.set_lines") as a:
        a.require_write()
        for part in removed:
            project_service.remove_line(project, part)
        for part, amount in wanted:
            project_service.set_line(project, part, amount)
        # Each joined call summarised only itself.
        a.summary = (
            f"Edited the bill of materials of {project.name}: "
            f"{len(wanted)} line(s) set, {len(removed)} removed"
        )
    return project_detail(project)


@tool(write=True)
def set_shopping_tick(part_id: Id, ticked: bool) -> dict:
    """Tick (got it) or untick a part on the shopping list. Ticks are shared by everyone,
    change no stock and are not in the audit log.

    A tick covers the amount to buy at that moment (see shopping_list); if more is needed
    later the part shows unticked again. Only a part on the list can be ticked.
    """
    part = get_row(PartType, part_id, "part")
    # The service stores no more than the current amount to buy.
    shopping.set_tick(part, MAX_TOTAL, ticked=ticked)
    if ticked and not any(row.part.pk == part.pk for row in shopping.build()):
        raise ToolError(f"{part.name} is not on the shopping list.")
    return {"part_id": part.pk, "part": part.name, "ticked": ticked}


@tool(write=False)
def find_by_code(code: Annotated[str, Field(max_length=100)]) -> dict:
    """What a printed label or QR code (9 characters starting with P, L or I) points to.

    `kind` says which: "part" gives `part`; "location" gives `location`; "item" (one
    stock row, such as a spool) gives `stock_item` and its `part`. Read only.
    """
    code = code.strip().upper()
    if not is_valid_code(code):
        raise ToolError(f"{code!r} is not a Hoardware code.")
    found = resolve_code(code)
    if found is None:
        raise ToolError(f"Nothing here has the code {code}.")
    if isinstance(found, PartType):
        return {"kind": "part", "part": part_dict(found)}
    if isinstance(found, Location):
        return {"kind": "location", "location": location_dicts([found])[0]}
    return {
        "kind": "item",
        "part": part_dict(found.part_type),
        "stock_item": stock_item_dict(found),
    }
