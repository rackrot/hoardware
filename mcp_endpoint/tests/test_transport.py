from concurrent.futures import ThreadPoolExecutor

import pytest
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


def test_bad_host_is_421(client):
    response = rpc(client, "tools/list", headers={"Host": "evil.example"})
    assert response.status_code == 421


def test_bad_origin_is_403(client):
    response = rpc(client, "tools/list", headers={"Origin": "http://evil.example"})
    assert response.status_code == 403


@pytest.mark.parametrize("path", ["/mcp/", "/mcpfoo", "/mcp/x"])
def test_near_miss_paths_reach_django(client, path):
    response = client.post(path, json={})
    assert (response.status_code, response.text) == (200, "django")


def test_registry_cleans_up_when_tool_raises(monkeypatch):
    calls = []
    monkeypatch.setattr(registry, "close_old_connections", lambda: calls.append(1))
    tool = registry.make_tool_decorator(MCPServer("x"))

    @tool(write=False)
    def boom():
        raise RuntimeError

    with pytest.raises(RuntimeError):
        boom()
    assert calls == [1]


def test_async_tools_are_rejected():
    tool = registry.make_tool_decorator(MCPServer("x"))

    async def nope(): ...

    with pytest.raises(TypeError):
        tool(write=False)(nope)


def test_placeholder_verify_rejects_every_token():
    from config.asgi import application

    for token in ("token-a", "", "anything"):
        response = rpc(TestClient(application), "tools/list", bearer=token)
        assert response.status_code == 401
