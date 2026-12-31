from mcp.server import MCPServer

server = MCPServer(
    "hoardware",
    instructions=(
        "Workshop inventory: search stock, check project availability, adjust and move "
        "stock, edit or delete parts, categories and locations, and view and manage "
        "part photos. To add a photo, call photo_upload_link and send the file over "
        "HTTP."
    ),
)
