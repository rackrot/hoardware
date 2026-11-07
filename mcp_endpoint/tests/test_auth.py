import asyncio

import pytest

from mcp_endpoint import auth
from mcp_endpoint.tests.conftest import rpc


@pytest.mark.parametrize("token", [None, "wrong"])
def test_missing_or_invalid_token_is_401(client, token):
    response = rpc(client, "tools/list", bearer=token)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {"error": "unauthorized"}


def test_non_bearer_scheme_is_401(client):
    response = client.post(
        "/mcp",
        json={},
        headers={
            "Authorization": "Basic token-a",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert response.status_code == 401


def test_verify_cleans_up_connections_even_when_it_raises(monkeypatch):
    calls = []
    monkeypatch.setattr(auth, "close_old_connections", lambda: calls.append(1))

    def boom(raw):
        raise RuntimeError

    with pytest.raises(RuntimeError):
        auth.BearerAuth(None, boom)._verify_and_cleanup("x")
    assert calls == [1]


def test_actor_is_reset_after_app_raises():
    from audit.context import SYSTEM_ACTOR, actor
    from mcp_endpoint.tests.conftest import ACTORS

    async def app(scope, receive, send):
        raise RuntimeError

    mw = auth.BearerAuth(app, ACTORS.get)
    scope = {"type": "http", "headers": [(b"authorization", b"Bearer token-a")]}
    with pytest.raises(RuntimeError):
        asyncio.run(mw(scope, None, None))
    assert actor() is SYSTEM_ACTOR
