from mcp.server import MCPServer

server = MCPServer(
    "hoardware",
    instructions="Workshop inventory: search stock, check project availability, adjust stock.",
)

# Registers the tools. Last, because the tool modules import `server` through the registry.
import mcp_endpoint.tools  # noqa: E402, F401
