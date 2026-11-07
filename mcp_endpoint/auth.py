"""Bearer-token ASGI middleware that binds the verified actor for the request."""

import json
from collections.abc import Callable

from asgiref.sync import sync_to_async
from django.db import close_old_connections

from audit.context import ActorContext, use_actor

Verify = Callable[[str], ActorContext | None]


class BearerAuth:
    def __init__(self, app, verify: Verify):
        self.app = app
        self._raw_verify = verify
        self._verify = sync_to_async(self._verify_and_cleanup)

    def _verify_and_cleanup(self, raw: str) -> ActorContext | None:
        try:
            return self._raw_verify(raw)
        finally:
            close_old_connections()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw = _bearer(scope)
        actor = await self._verify(raw) if raw else None
        if actor is None:
            await _unauthorized(send)
            return
        with use_actor(actor):
            await self.app(scope, receive, send)


def _bearer(scope) -> str:
    for name, value in scope["headers"]:
        if name == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer":
                return token.strip()
    return ""


async def _unauthorized(send) -> None:
    body = json.dumps({"error": "unauthorized"}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b"Bearer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
