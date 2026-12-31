"""MCP tools. Importing this package registers them on `mcp_endpoint.server.server`."""

from mcp_endpoint.tools import catalog, csv_import, photos, projects, read, write

__all__ = ["catalog", "csv_import", "photos", "projects", "read", "write"]
