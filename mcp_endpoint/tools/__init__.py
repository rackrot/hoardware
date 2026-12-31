"""MCP tools. Importing this package registers them on `mcp_endpoint.server.server`."""

from mcp_endpoint.tools import catalog, photos, projects, read, write

__all__ = ["catalog", "photos", "projects", "read", "write"]
