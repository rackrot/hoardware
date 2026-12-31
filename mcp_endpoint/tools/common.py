"""Shared pieces for the tools: argument types, id lookups and error mapping.

`tool(write=...)` is `mcp_endpoint.registry.tool` (read-only guard, connection cleanup)
with service exceptions mapped to `ToolError` inside it. A refusal from a service carries a
message meant for the caller; anything else is logged here and answered generically.
"""

import functools
import hashlib
import inspect
import json
import logging
import re
import unicodedata
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from typing import Annotated

from django.core.exceptions import (
    NON_FIELD_ERRORS,
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.db import DatabaseError, transaction
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictInt, StrictStr
from pydantic_core import to_jsonable_python

from audit.context import actor, use_actor
from audit.models import AuditEvent
from inventory.services.catalog import CatalogError
from inventory.services.stock import StockError
from inventory.units import parse_quantity
from mcp_endpoint import registry
from mcp_endpoint.server import server
from projects.services.projects import ProjectError, ShortfallError

logger = logging.getLogger("mcp_endpoint.tools")

# Strict: JSON integers only (no "5", 5.0 or true). Row ids are positive and fit SQLite.
Id = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
Offset = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Reason = Annotated[str, Field(max_length=200)]
# A decimal quantity as text ("12.5") or a whole number; floats and booleans are rejected.
Quantity = StrictStr | StrictInt
# Names one intended change, so that a retry of the call applies it once.
RequestId = Annotated[str, Field(min_length=1, max_length=64)] | None

DEFAULT_LIMIT = 25
_MAX_QUANTITY_TEXT = 40
_BUSY = "The database is busy; nothing was changed. Try again."
_INTERNAL = "Internal error; the details are in the server log."
_REQUEST_ID_HELP = """
`request_id` makes a retry safe: give a new unique value (a UUID) for each intended change,
and reuse it only to retry that same call. A repeat changes nothing and returns the current
state with `already_applied`, `applied_at` and `undone`.
"""


# A plain decimal, optionally followed by its unit ("6 in").
_QUANTITY_TEXT = re.compile(
    r"[+-]?\d+(\.\d+)?( ?[a-z_][a-z_ ]*)?", re.ASCII | re.IGNORECASE
)


def clean_name(name: str) -> str:
    """A display name stripped of surrounding space; empty or control characters (newline,
    NUL, ...) are a `ToolError`."""
    name = name.strip()
    if not name:
        raise ToolError("name must not be blank.")
    if any(unicodedata.category(c) == "Cc" for c in name):
        raise ToolError("name must not contain control characters.")
    return name


def parse_qty(value: str | int, unit: str, name: str, **kwargs) -> int:
    """Display quantity to integer base units for `unit`, or a `ToolError` naming `name`.

    Text must be plain ASCII decimal ("12", "-0.5", "+3"): no exponent, separators,
    trailing or leading point, or non-ASCII digits. A unit of the same kind may follow
    ("6 in"); it is converted.
    """
    if len(str(value)) > _MAX_QUANTITY_TEXT:
        raise ToolError(f"{name} is too long to be a quantity")
    if isinstance(value, str) and not _QUANTITY_TEXT.fullmatch(value.strip()):
        raise ToolError(
            f"{name}: {value!r} is not a plain decimal number such as '12' or '0.5'"
        )
    try:
        return parse_quantity(value, unit, **kwargs)
    except ValueError as exc:
        raise ToolError(f"{name}: {exc}") from None


def get_row(model, pk: int, label: str):
    """The row with this id or a `ToolError` saying it does not exist."""
    try:
        return model.objects.get(pk=pk)
    except ObjectDoesNotExist:
        raise ToolError(f"No {label} with id {pk}.") from None


def page(queryset_or_list, limit: int, offset: int = 0) -> tuple[list, bool]:
    """`limit` items after the first `offset`, and whether more exist."""
    items = list(queryset_or_list[offset : offset + limit + 1])
    return items[:limit], len(items) > limit


def _validation_message(exc: ValidationError) -> str:
    if hasattr(exc, "error_dict"):
        return "; ".join(
            " ".join(messages)
            if field == NON_FIELD_ERRORS
            else f"{field}: {' '.join(messages)}"
            for field, messages in exc.message_dict.items()
        )
    return " ".join(exc.messages)


def _shortfall_message(exc: ShortfallError) -> str:
    missing = "; ".join(
        f"{part.name} (part_id {part.pk})" for part, _ in exc.shortfalls
    )
    return f"{exc} Short parts: {missing}. Nothing was changed."


def to_tool_error(exc: Exception) -> ToolError:
    """Map an exception from a tool body to the error the caller sees."""
    if isinstance(exc, ShortfallError):
        return ToolError(_shortfall_message(exc))
    if isinstance(exc, StockError | CatalogError | ProjectError):
        return ToolError(str(exc))
    if isinstance(exc, ValidationError):
        return ToolError(_validation_message(exc))
    if isinstance(exc, PermissionDenied):
        return ToolError("This token is read-only; write tools are disabled.")
    # SQLite says "database is locked", PostgreSQL "canceling statement due to lock timeout".
    if isinstance(exc, DatabaseError) and any(
        words in str(exc) for words in ("locked", "lock timeout")
    ):
        return ToolError(_BUSY)
    logger.error("MCP tool failed unexpectedly", exc_info=exc)
    return ToolError(_INTERNAL)


def once(
    current: Callable[[AuditEvent, dict], dict],
    *,
    writes: Callable[[dict], bool] = lambda arguments: True,
):
    """Apply a write tool's change once per token and `request_id`. Goes under `tool`.

    The call must record exactly one audit event, which stores the id and a hash of the
    other arguments; a call that changes nothing stores nothing. `current` builds the reply
    to a repeat from that event and the arguments. `writes` is false for a preview."""

    def decorate(func):
        signature = inspect.signature(func)

        @functools.wraps(func)
        def guarded(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            arguments = bound.arguments
            request_id = arguments["request_id"]
            if request_id is None or not writes(arguments):
                return func(**arguments)
            call = {k: v for k, v in arguments.items() if k != "request_id"}
            values = to_jsonable_python(call, fallback=str)
            text = json.dumps([func.__name__, values], sort_keys=True)
            request_hash = hashlib.sha256(text.encode()).hexdigest()
            # The write lock is held from here, so no other call can take the id between
            # the lookup and the event.
            with transaction.atomic():
                event = AuditEvent.objects.filter(
                    token_id=actor().token_id, request_id=request_id
                ).first()
                if event is None:
                    ctx = replace(
                        actor(), request_id=request_id, request_hash=request_hash
                    )
                    with use_actor(ctx):
                        return func(**arguments)
                if event.request_hash != request_hash:
                    raise ToolError(
                        "request_id was already used for a different call; nothing was "
                        "changed. Give a new one for a new change."
                    )
                try:
                    state = current(event, arguments)
                except ObjectDoesNotExist:  # deleted or undone since
                    state = {}
                return {
                    **state,
                    "already_applied": True,
                    "applied_at": event.at.isoformat(),
                    "undone": event.undone_at is not None,
                }

        guarded.__doc__ = f"{inspect.cleandoc(func.__doc__)}\n{_REQUEST_ID_HELP}"
        return guarded

    return decorate


def _reject_unknown_arguments(name: str) -> None:
    """The SDK drops arguments a tool does not declare; a misspelled optional argument on a
    write tool would then be silently ignored, so unknown arguments are an error."""
    arguments = server._tool_manager.get_tool(name).fn_metadata.arg_model  # noqa: SLF001
    arguments.model_config["extra"] = "forbid"
    arguments.model_rebuild(force=True)


def tool(*, write: bool, atomic: bool = True):
    """Register a tool: the registry's read-only guard outermost, error mapping inside.

    A write tool holds the write lock from before it reads, so a typed amount is parsed
    in the unit it is then stored in. `atomic=False` opts out, for a tool that does slow
    I/O and leaves its transaction to the service."""

    def decorate(func):
        @functools.wraps(func)
        def mapped(*args, **kwargs):
            try:
                with transaction.atomic() if write and atomic else nullcontext():
                    return func(*args, **kwargs)
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001 (every failure is mapped or logged)
                raise to_tool_error(exc) from None

        registered = registry.tool(write=write)(mapped)
        _reject_unknown_arguments(func.__name__)
        return registered

    return decorate
