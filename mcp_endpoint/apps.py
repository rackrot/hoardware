from django.apps import AppConfig


class McpEndpointConfig(AppConfig):
    name = "mcp_endpoint"

    def ready(self) -> None:
        # Registers the tools on `server`. Importing them here, after every module has
        # loaded, keeps `registry` and `server` free of an import cycle.
        import mcp_endpoint.tools  # noqa: F401, PLC0415
