"""Bulk load over MCP: the web importer's preview and apply (`inventory.csvio`)."""

from dataclasses import asdict
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from audit.models import AuditEvent
from inventory import csvio
from inventory.views_data import PREVIEW_ROWS
from mcp_endpoint.tools.common import RequestId, once, tool

# Characters; `csvio` also checks the size in bytes, as for an upload.
CsvText = Annotated[str, Field(max_length=csvio.MAX_BYTES)]


def _imported(event: AuditEvent, arguments: dict) -> dict:
    return {"applied": True, "sha256": arguments["expected_sha256"]}


# A preview writes nothing, so it must not hold the write lock; apply_import has its own
# transaction.
@tool(write=True, atomic=False)
@once(_imported, writes=lambda arguments: arguments["expected_sha256"] is not None)
def import_csv(
    kind: Literal["parts", "stock"],
    csv_text: CsvText,
    expected_sha256: str | None = None,
    request_id: RequestId = None,
) -> dict:
    """Bulk create or update parts or stock from CSV text. Writes data when confirmed.

    Call it first WITHOUT `expected_sha256`: nothing is written, and the reply lists what
    each row would do, the errors and the text's `sha256`. Show the user, then repeat
    with the same `csv_text` and that `expected_sha256` to apply it, all or nothing.

    The first line names the columns. `parts`: category, name, unit, and optionally mark,
    tracked_individually, is_tool, min_stock, supplier_url, price, container,
    container_size, notes, attr:<key>. `stock` (import parts first): category, part,
    location_path ("Shelf > Bin"), quantity, and optionally label, code, unit,
    full_amount. At most 5 MB, 20,000 rows and 2,000 rows that create or update.
    """
    data = csv_text.encode()
    if expected_sha256 is None:
        plan = csvio.plan_import(data, kind)
    else:
        try:
            plan = csvio.apply_import(data, kind, expected_sha256=expected_sha256)
        except csvio.ImportConflict as exc:
            raise ToolError(f"Nothing was imported. {exc}") from None
    rows = [r for r in plan.rows if r.status != "error"]
    return {
        "applied": expected_sha256 is not None,
        "sha256": plan.sha256,
        "counts": plan.counts,
        "errors": [asdict(r) for r in plan.errors],
        "rows": [asdict(r) for r in rows[:PREVIEW_ROWS]],
        "truncated": plan.truncated or len(rows) > PREVIEW_ROWS,
    }
