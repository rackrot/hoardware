"""ASGI dispatcher: /mcp goes to the MCP app behind bearer auth, the rest to Django."""

from django.conf import settings
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from inventory import csvio
from inventory.views_photos import UPLOAD_OVERHEAD
from mcp_endpoint.auth import BearerAuth, Verify
from mcp_endpoint.server import server

# Installed mcp 2.3.0: MCPServer.streamable_http_app(*, streamable_http_path='/mcp',
# json_response=False, stateless_http=False, event_store=None, retry_interval=None,
# max_request_body_size=4194304, session_idle_timeout=1800, max_sessions=10000,
# transport_security=None, host='127.0.0.1'). The plan's argument names match.
# ALLOWED_HOSTS wildcard entries ('*', '.example.com') are copied literally into the
# allowed hosts/origins, so they do not match and the SDK answers 421 on /mcp: list
# exact hostnames. The MCP URL must be exactly /mcp (no trailing slash).


def settings_from_django() -> TransportSecuritySettings:
    hosts: list[str] = []
    origins: list[str] = []
    for host in settings.ALLOWED_HOSTS:
        hosts += [host, f"{host}:*"]
        for scheme in ("http", "https"):
            origins += [f"{scheme}://{host}", f"{scheme}://{host}:*"]
    if settings.HOARDWARE_BASE_URL:
        origins.append(settings.HOARDWARE_BASE_URL.rstrip("/"))
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)


def build_app(django_app, verify: Verify, mcp_server: MCPServer = server):
    mcp_app = BearerAuth(
        mcp_server.streamable_http_app(
            stateless_http=True,
            json_response=True,
            transport_security=settings_from_django(),
            # import_csv takes the web importer's largest file, and a JSON encoder may
            # write each of its bytes as a six-byte \uXXXX escape.
            max_request_body_size=6 * csvio.MAX_BYTES + UPLOAD_OVERHEAD,
        ),
        verify,
    )

    async def lifespan(receive, send):
        await receive()  # lifespan.startup
        manager = mcp_server.session_manager.run()
        try:
            await manager.__aenter__()
        except Exception as exc:
            await send({"type": "lifespan.startup.failed", "message": str(exc)})
            raise
        await send({"type": "lifespan.startup.complete"})
        await receive()  # lifespan.shutdown
        await manager.__aexit__(None, None, None)
        await send({"type": "lifespan.shutdown.complete"})

    async def application(scope, receive, send):
        if scope["type"] == "lifespan":
            await lifespan(receive, send)
        elif scope["type"] == "http" and scope["path"] == "/mcp":
            await mcp_app(scope, receive, send)
        else:
            await django_app(scope, receive, send)

    return application
