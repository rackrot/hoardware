from mcp.server import MCPServer

server = MCPServer(
    "hoardware",
    instructions=(
        "Workshop inventory: search stock, check project availability, adjust and move "
        "stock, edit or delete parts, categories and locations, edit projects and their "
        "bills of materials, tick the shopping list, look up label codes, bulk import "
        "parts and stock from CSV, and view and manage part photos. To add a photo from "
        "a public image URL call add_photo_from_url; for a file, call "
        "photo_upload_link and send it over HTTP. Where a tool takes request_id, give each "
        "intended change a new UUID and reuse it only to retry that same call."
    ),
)
