import logging

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration


def init_sentry(
    dsn: str, environment: str, release: str, traces_sample_rate: float
) -> bool:
    """Start Sentry when the DSN is non-empty; otherwise do nothing."""
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=environment or None,
        release=release or None,
        traces_sample_rate=traces_sample_rate,
        # sentry-sdk 3 no longer reports logger.error by default. Without this, unexpected MCP
        # tool errors (logged, not raised) and errors outside Django (uvicorn logs them) are lost.
        integrations=[
            LoggingIntegration(
                level=None, event_level=logging.ERROR, breadcrumb_level=None
            )
        ],
        # No PII, cookies, headers or request bodies (sentry-sdk 3 replaced send_default_pii).
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            # Query strings of fetched photo URLs can carry access keys.
            "url_query_params": {"mode": "off"},
            # Frame locals hold passwords, bearer and session tokens and tool arguments; the MCP
            # integration would record every tool's arguments and results in its spans.
            "stack_frame_variables": False,
            "mcp": {"inputs": False, "outputs": False},
            # SQL parameters include the session key and password hashes.
            "database_query_data": False,
        },
        max_request_body_size="never",
    )
    return True
