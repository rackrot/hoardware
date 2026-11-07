"""The ``@tool`` decorator: read-only enforcement and per-thread DB connection cleanup."""

import functools
import inspect
from collections.abc import Callable

from django.db import close_old_connections
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from audit.context import actor
from mcp_endpoint.server import server


def make_tool_decorator(target: MCPServer) -> Callable[..., Callable]:
    def tool(write: bool):
        def decorate(func):
            if inspect.iscoroutinefunction(func):
                raise TypeError(f"{func.__name__}: MCP tools must be sync functions")

            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                try:
                    if write:
                        current = actor()
                        # Fail closed: an unbound actor falls back to the system actor.
                        if current.source != "mcp":
                            raise ToolError(
                                "No authenticated MCP actor; write refused."
                            )
                        if current.read_only:
                            raise ToolError(
                                "This token is read-only; write tools are disabled."
                            )
                    return func(*args, **kwargs)
                finally:
                    # Tools run in an SDK worker thread; connections are per thread.
                    close_old_connections()

            return target.tool(annotations=ToolAnnotations(read_only_hint=not write))(
                wrapper
            )

        return decorate

    return tool


tool = make_tool_decorator(server)
