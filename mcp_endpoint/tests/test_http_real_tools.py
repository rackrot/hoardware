"""The real ASGI app with the real tools and real bearer tokens, over plain HTTP JSON-RPC."""

import base64
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from accounts.tokens import create_token, revoke, verify
from audit.context import use_actor
from audit.models import AuditEvent
from inventory.models import PartType
from inventory.services import photos, stock
from inventory.tests.factories import make_location, make_part
from inventory.tests.test_photo_processing import image_bytes
from mcp_endpoint.asgi import build_app
from mcp_endpoint.tests.conftest import HEADERS, rpc
from projects.tests.helpers import verify_clean

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(scope="module")
def http():
    """One app for the whole module.

    The real server's StreamableHTTPSessionManager.run() may be entered only once per
    process, so a second TestClient on the real app (here or in another test module)
    would fail. Keep every real-app HTTP test in this file and share this client.
    """
    from accounts.tokens import verify

    async def django_stub(scope, receive, send):
        await PlainTextResponse("django")(scope, receive, send)

    with TestClient(build_app(django_stub, verify)) as client:
        yield client


def call(http, tool: str, bearer: str, **arguments) -> dict:
    response = rpc(
        http, "tools/call", {"name": tool, "arguments": arguments}, bearer=bearer
    )
    assert response.status_code == 200
    return response.json()["result"]


def text(result: dict) -> str:
    return result["content"][0]["text"]


@pytest.fixture
def raw(user):
    return create_token(user, "claude")[1]


def test_valid_token_lists_all_tools_and_runs_a_read_end_to_end(http, raw) -> None:
    part = make_part(name="M3 screw")
    stock.receive(part, make_location(), 40)

    listed = rpc(http, "tools/list", bearer=raw).json()["result"]["tools"]
    assert len(listed) == 41
    result = call(http, "search_parts", raw, query="screw")

    assert result["isError"] is False
    found = json.loads(text(result))["parts"]
    assert [(p["id"], p["on_hand"]["amount"]) for p in found] == [(part.pk, "40")]


def test_write_end_to_end_is_attributed_to_the_token_and_keeps_stock_clean(
    http, raw, user
) -> None:
    part = make_part()
    place = make_location()

    result = call(
        http, "adjust_stock", raw, part_id=part.pk, delta="12", location_id=place.pk
    )

    assert result["isError"] is False
    event = AuditEvent.objects.latest("id")
    assert (event.source, event.user_id, event.action) == (
        "mcp",
        user.pk,
        "stock.receive",
    )
    assert event.token_name == "claude"  # noqa: S105
    assert PartType.objects.get(pk=part.pk).on_hand == 12
    verify_clean()


def test_a_csv_near_the_web_size_limit_fits_in_one_request(http, raw) -> None:
    rows = "".join(f"Bolts,M{i},count,{'é' * 4000}\n" for i in range(600))
    csv_text = "category,name,unit,notes\n" + rows  # 4.8 MB of the 5 MiB cap
    params = {
        "name": "import_csv",
        "arguments": {"kind": "parts", "csv_text": csv_text},
    }
    # json.dumps writes each "é" as \u00e9, three times its size in the CSV.
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    )

    response = http.post(
        "/mcp",
        content=body,
        headers={**HEADERS, "Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    assert json.loads(text(result))["counts"]["create"] == 600


def test_read_only_token_reads_but_cannot_write(http, user) -> None:
    viewer = create_token(user, "viewer", read_only=True)[1]
    part = make_part()
    stock.receive(part, make_location(), 5)
    events = AuditEvent.objects.count()

    assert call(http, "search_parts", viewer)["isError"] is False
    refused = call(http, "adjust_stock", viewer, part_id=part.pk, delta="1")

    assert refused["isError"] is True
    assert "read-only" in text(refused)
    assert PartType.objects.get(pk=part.pk).on_hand == 5
    assert AuditEvent.objects.count() == events


def test_revoked_token_is_rejected_on_its_next_call(http, user) -> None:
    token, raw = create_token(user, "short-lived")
    assert call(http, "low_stock", raw)["isError"] is False

    revoke(token)

    assert rpc(http, "tools/list", bearer=raw).status_code == 401


def test_expired_token_is_rejected(http, user) -> None:
    _, raw = create_token(user, "old", expires_at=timezone.now() - timedelta(minutes=1))
    assert rpc(http, "tools/list", bearer=raw).status_code == 401


def test_token_of_a_deactivated_user_is_rejected(http, user, raw) -> None:
    user.is_active = False
    user.save()
    assert rpc(http, "tools/list", bearer=raw).status_code == 401


@pytest.mark.parametrize(
    "bearer",
    [
        None,
        "garbage",
        "hw_",
        "hw_short_secret",
        "hw_AAAAAAAA_" + "x" * 43,  # well-formed, unknown prefix
    ],
)
def test_missing_or_malformed_token_is_401(http, bearer) -> None:
    response = rpc(http, "tools/list", bearer=bearer)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_tampered_secret_is_401(http, raw) -> None:
    flipped = raw[:-1] + ("A" if raw[-1] != "A" else "B")
    assert rpc(http, "tools/list", bearer=flipped).status_code == 401


def test_bad_arguments_and_internal_failures_return_tool_errors_not_tracebacks(
    http, raw, monkeypatch
) -> None:
    part = make_part()
    bad = call(http, "get_part", raw, part_id="seven")
    assert bad["isError"] is True and "part_id" in text(bad)

    def boom(*args, **kwargs):
        raise RuntimeError("secret SQL at /srv/db.sqlite3")

    monkeypatch.setattr(stock, "adjust", boom)
    stock.receive(part, make_location(), 1)
    failed = call(http, "adjust_stock", raw, part_id=part.pk, delta="1")
    assert failed["isError"] is True
    assert "secret" not in text(failed) and "Traceback" not in text(failed)


def test_get_photo_returns_the_image_and_refuses_a_removed_one(http, user, raw) -> None:
    with use_actor(verify(raw)):
        photo = photos.add_photo(make_part(), io.BytesIO(image_bytes()))

    result = call(http, "get_photo", raw, photo_id=photo.pk, size="full")

    assert result["isError"] is False
    (content,) = result["content"]
    assert (content["type"], content["mimeType"]) == ("image", "image/webp")
    with photo.file.open("rb") as stored:
        assert base64.b64decode(content["data"]) == stored.read()

    with use_actor(verify(raw)):
        photos.remove_photo(photo)
    assert call(http, "get_photo", raw, photo_id=photo.pk)["isError"] is True


def test_other_paths_still_reach_django(http) -> None:
    assert http.get("/elsewhere").text == "django"


def test_parallel_calls_from_three_tokens_keep_their_own_attribution(
    http, user
) -> None:
    other = get_user_model().objects.create_user("second", password="pw")  # noqa: S106
    tokens = [
        (create_token(user, "writer-a"), False),
        (create_token(other, "writer-b"), False),
        (create_token(user, "viewer", read_only=True), True),
    ]
    place = make_location()
    calls = [(i, tokens[i % 3], make_part(name=f"parallel-{i}")) for i in range(30)]

    def run(item):
        i, ((_, raw), _), part = item
        return call(
            http, "adjust_stock", raw, part_id=part.pk, delta="1", location_id=place.pk
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(run, calls))

    for (i, ((token, _), read_only), part), result in zip(calls, results, strict=True):
        events = AuditEvent.objects.filter(summary__endswith=f"parallel-{i}")
        part.refresh_from_db()
        if read_only:
            assert result["isError"] is True and "read-only" in text(result)
            assert not events.exists() and part.on_hand == 0
        else:
            assert result["isError"] is False
            event = events.get()
            assert (event.user_id, event.token_id) == (token.user_id, token.pk)
            assert event.source == "mcp" and part.on_hand == 1
    assert AuditEvent.objects.filter(summary__contains="parallel-").count() == 20
    verify_clean()
