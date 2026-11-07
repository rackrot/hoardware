from mcp_endpoint.tests.conftest import call_tool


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
