import json
import logging

import pytest
import sentry_sdk

from config.sentry import init_sentry


def test_sentry_is_a_no_op_without_a_dsn():
    assert init_sentry("", "", "", 0.1) is False
    assert not sentry_sdk.get_client().is_active()


@pytest.fixture
def sent(monkeypatch):
    assert init_sentry("https://key@example.invalid/1", "dev", "abc123", 1.0)
    client = sentry_sdk.get_client()
    envelopes = []
    monkeypatch.setattr(client.transport, "capture_envelope", envelopes.append)
    yield envelopes
    client.close()
    sentry_sdk.get_global_scope().set_client(None)


def test_logged_errors_are_reported_without_frame_locals(sent):
    def fail():
        password = "-".join(
            ["hunter2", "secret"]
        )  # not a literal in the source context
        raise RuntimeError(f"boom {len(password)}")

    try:
        fail()
    except RuntimeError:
        logging.getLogger("mcp_endpoint.tools").error("failed", exc_info=True)

    body = json.dumps([item.payload.json for e in sent for item in e.items])
    assert "boom 14" in body
    assert "hunter2-secret" not in body
