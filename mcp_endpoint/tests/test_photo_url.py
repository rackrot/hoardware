"""`add_photo_from_url`: what it may connect to and how much it reads. Only the sockets are
fake (see `FakeInternet`); no test makes a network call."""

from types import SimpleNamespace

import pytest

from accounts.tokens import create_token, verify
from audit.context import use_actor
from inventory.models import PartPhoto
from inventory.tests.factories import make_part
from mcp_endpoint.tests.conftest import PHOTO_URL, reply
from mcp_endpoint.tests.test_tools import call, tool_error
from mcp_endpoint.tools import photos as photo_tools

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def as_mcp(user):
    with use_actor(verify(create_token(user, "claude")[1])):
        yield


def test_adds_the_image_without_holding_the_write_lock(web) -> None:
    web.pages["/moved"] = reply(status="302 Found", headers="Location: /drill.jpg\r\n")

    photo = call(
        "add_photo_from_url", part_id=make_part().pk, url="http://photos.example/moved"
    )

    assert PartPhoto.objects.get().pk == photo["id"]
    assert web.requests == [
        ("photos.example", "/moved"),
        ("photos.example", "/drill.jpg"),
    ]
    assert web.locked and not any(web.locked)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/drill.jpg",
        "http://[::ffff:10.0.0.1]/drill.jpg",
        "http://100.64.0.1/drill.jpg",
        "http://169.254.169.254/drill.jpg",
        "http://inside.example/drill.jpg",
    ],
)
def test_private_addresses_are_refused(web, url) -> None:
    error = tool_error("add_photo_from_url", part_id=make_part().pk, url=url)

    assert "not on the public internet" in error
    assert web.requests == []


def test_a_redirect_to_a_private_address_is_refused(web) -> None:
    web.pages["/moved"] = reply(
        status="302 Found", headers="Location: http://inside.example/drill.jpg\r\n"
    )

    error = tool_error(
        "add_photo_from_url",
        part_id=make_part().pk,
        url="http://user:hunter2@photos.example/moved",
    )

    assert "not on the public internet" in error
    assert "hunter2" not in error
    assert web.requests == [("photos.example", "/moved")]


def test_the_download_stops_at_the_size_limit(web, settings) -> None:
    settings.HOARDWARE_PHOTO_MAX_BYTES = 100
    web.pages["/drill.jpg"] = [*reply(b"x" * 60), *[b"x" * 60] * 5]

    error = tool_error("add_photo_from_url", part_id=make_part().pk, url=PHOTO_URL)

    assert "larger than 100 bytes" in error
    assert len(web.unread) == 4
    assert not PartPhoto.objects.exists()


def test_redirects_count_against_the_deadline(web, monkeypatch) -> None:
    for path, target in (("/a", "/b"), ("/b", "/drill.jpg")):
        web.pages[path] = reply(status="302 Found", headers=f"Location: {target}\r\n")
    # Each request takes 6 of the 10 seconds.
    clock = SimpleNamespace(monotonic=lambda: 6 * len(web.requests))
    monkeypatch.setattr(photo_tools, "time", clock)

    error = tool_error(
        "add_photo_from_url", part_id=make_part().pk, url="http://photos.example/a"
    )

    assert "took too long" in error
    assert [path for _, path in web.requests] == ["/a", "/b"]
