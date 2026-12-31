import httpcore2
import pytest
from django.db import connection
from mcp.server import MCPServer
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from audit.context import ActorContext, actor
from inventory.tests.test_photo_processing import image_bytes
from mcp_endpoint.asgi import build_app
from mcp_endpoint.registry import make_tool_decorator

HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}

# Stand-in for accounts.tokens.verify (S3): token string -> actor.
ACTORS = {
    "token-a": ActorContext(1, "alice", 1, "a", "mcp", read_only=False),
    "token-b": ActorContext(2, "bob", 2, "b", "mcp", read_only=False),
    "token-ro": ActorContext(3, "carol", 3, "ro", "mcp", read_only=True),
}


PHOTO_URL = "http://photos.example/drill.jpg"


def reply(body: bytes = b"", status: str = "200 OK", headers: str = "") -> list[bytes]:
    head = f"HTTP/1.1 {status}\r\nConnection: close\r\n{headers}\r\n"
    return [head.encode(), body]


class FakeInternet:
    """Stands in for the sockets only, so httpx-secure's address checks really run: it
    sees the address each name "resolved" to, as a connected socket reports it."""

    def __init__(self) -> None:
        self.names = {
            "photos.example": "93.184.216.34",
            "inside.example": "10.0.0.5",
        }
        self.pages = {"/drill.jpg": reply(image_bytes())}
        self.requests: list[tuple[str, str]] = []  # (Host header, path)
        self.locked: list[bool] = []
        self.unread: list[bytes] = []

    def connect(self, host: str, port: int) -> httpcore2.NetworkStream:
        self.locked.append(connection.in_atomic_block)
        internet = self
        peer = (self.names.get(host, host), port)

        class Stream(httpcore2.NetworkStream):
            def write(self, buffer, timeout=None):
                if not buffer.startswith(b"GET "):
                    return
                lines = buffer.decode().split("\r\n")
                path = lines[0].split(" ")[1]
                name = next(x[6:] for x in lines if x.startswith("Host: "))
                internet.requests.append((name, path))
                internet.unread = list(internet.pages[path])

            def read(self, max_bytes, timeout=None):
                return internet.unread.pop(0) if internet.unread else b""

            def close(self):
                pass

            def get_extra_info(self, info):
                return peer if info == "server_addr" else None

        return Stream()


@pytest.fixture
def web(monkeypatch) -> FakeInternet:
    internet = FakeInternet()
    monkeypatch.setattr(
        httpcore2.SyncBackend,
        "connect_tcp",
        lambda backend, host, port, *args, **kwargs: internet.connect(host, port),
    )
    return internet


def fake_verify(raw: str) -> ActorContext | None:
    return ACTORS.get(raw)


@pytest.fixture
def mutations() -> dict:
    return {"count": 0}


@pytest.fixture
def test_server(mutations) -> MCPServer:
    server = MCPServer("test")
    tool = make_tool_decorator(server)

    @tool(write=False)
    def whoami() -> str:
        return actor().username

    @tool(write=True)
    def mutate() -> str:
        mutations["count"] += 1
        return "done"

    return server


@pytest.fixture
def client(test_server):
    async def django_stub(scope, receive, send):
        await PlainTextResponse("django")(scope, receive, send)

    with TestClient(build_app(django_stub, fake_verify, mcp_server=test_server)) as c:
        yield c


def rpc(
    client,
    method: str,
    params: dict | None = None,
    bearer: str | None = "token-a",
    headers: dict | None = None,
):
    headers = {**HEADERS, **(headers or {})}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers=headers)


def call_tool(client, name: str, bearer: str | None = "token-a") -> dict:
    return rpc(client, "tools/call", {"name": name, "arguments": {}}, bearer).json()[
        "result"
    ]
