import os

import pytest

# Playwright's sync API runs an event loop in the test thread, which makes Django's
# async-safety guard reject ORM/DB setup done by the live_server fixture.
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")


@pytest.fixture
def logged_in_page(page, live_server, client_logged_in, settings):
    """A Playwright page carrying a session for the `user` fixture."""
    cookie = client_logged_in.cookies[settings.SESSION_COOKIE_NAME].value
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": cookie,
                "url": live_server.url,
            }
        ]
    )
    return page
