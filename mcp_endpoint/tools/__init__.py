"""MCP tools. Importing this package registers them on `mcp_endpoint.server.server`."""

from mcp_endpoint.tools import catalog, photos, read, write

__all__ = ["catalog", "photos", "read", "write"]
