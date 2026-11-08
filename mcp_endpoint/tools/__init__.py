"""MCP tools. Importing this package registers them on `mcp_endpoint.server.server`."""

from mcp_endpoint.tools import read, write

__all__ = ["read", "write"]
