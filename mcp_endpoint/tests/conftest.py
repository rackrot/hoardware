import pytest
from mcp.server import MCPServer
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from audit.context import ActorContext, actor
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
