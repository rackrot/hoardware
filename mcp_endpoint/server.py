from mcp.server import MCPServer

server = MCPServer(
    "hoardware",
    instructions=(
        "Workshop inventory: search stock, check project availability, adjust and move "
        "stock, and edit or delete parts, categories and locations."
    ),
)
