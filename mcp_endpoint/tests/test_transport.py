from concurrent.futures import ThreadPoolExecutor

from mcp.server import MCPServer
from starlette.testclient import TestClient

from mcp_endpoint import registry
from mcp_endpoint.asgi import build_app
from mcp_endpoint.tests.conftest import call_tool, fake_verify, rpc


def test_tools_list_and_call_work_over_plain_json_rpc(client):
    listed = rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in listed} == {"whoami", "mutate"}
    by_name = {t["name"]: t for t in listed}
    assert by_name["whoami"]["annotations"]["readOnlyHint"] is True
    assert by_name["mutate"]["annotations"]["readOnlyHint"] is False

    result = call_tool(client, "whoami")
    assert result["content"][0]["text"] == "alice"


def test_non_mcp_path_reaches_django(client):
    response = client.get("/anything")
    assert (response.status_code, response.text) == (200, "django")


def test_lifespan_startup_and_shutdown_run_once():
    events = []

    class Manager:
        async def __aenter__(self):
            events.append("enter")

        async def __aexit__(self, *exc):
            events.append("exit")

    class Server:
        session_manager = type("S", (), {"run": staticmethod(lambda: Manager())})

        def streamable_http_app(self, **kwargs):
            return MCPServer("x").streamable_http_app(**kwargs)

    async def django_stub(scope, receive, send): ...

    with TestClient(build_app(django_stub, fake_verify, mcp_server=Server())):
        assert events == ["enter"]
    assert events == ["enter", "exit"]


def test_concurrent_calls_see_their_own_actor(client):
    tokens = ["token-a", "token-b"] * 5
    expected = {"token-a": "alice", "token-b": "bob"}

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda t: (t, call_tool(client, "whoami", t)), tokens))

    assert [r["content"][0]["text"] for _, r in results] == [
        expected[t] for t, _ in results
    ]


def test_each_tool_call_closes_old_connections_once(client, monkeypatch):
    calls = []
    monkeypatch.setattr(registry, "close_old_connections", lambda: calls.append(1))

    for _ in range(5):
        call_tool(client, "whoami")

    assert len(calls) == 5
