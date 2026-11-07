import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_endpoint.registry import make_tool_decorator
from mcp_endpoint.tests.conftest import call_tool


def test_write_tool_without_bound_actor_is_refused(test_server, mutations, monkeypatch):
    # Called on the main thread, where other tests may have left a DB connection.
    monkeypatch.setattr("mcp_endpoint.registry.close_old_connections", lambda: None)

    @make_tool_decorator(test_server)(write=True)
    def bump() -> str:
        mutations["count"] += 1
        return "done"

    with pytest.raises(ToolError):
        bump()
    assert mutations["count"] == 0


def test_read_only_actor_cannot_run_write_tool(client, mutations):
    result = call_tool(client, "mutate", bearer="token-ro")
    assert result["isError"] is True
    assert "read-only" in result["content"][0]["text"]
    assert mutations["count"] == 0


def test_read_only_actor_can_run_read_tool(client):
    assert (
        call_tool(client, "whoami", bearer="token-ro")["content"][0]["text"] == "carol"
    )


def test_write_actor_can_run_write_tool(client, mutations):
    result = call_tool(client, "mutate", bearer="token-a")
    assert not result.get("isError")
    assert mutations["count"] == 1
