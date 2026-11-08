import os
from io import BytesIO

import pytest
from PIL import Image

# Playwright's sync API runs an event loop in the test thread, which makes Django's
# async-safety guard reject ORM/DB setup done by the live_server fixture.
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")


@pytest.fixture
def console_errors(page) -> list[str]:
    """Console errors and uncaught page exceptions seen so far on `page`."""
    errors: list[str] = []
    page.on(
        "console",
        lambda msg: (
            errors.append(f"{msg.text} ({msg.location['url']})")
            if msg.type == "error"
            else None
        ),
    )
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    return errors


@pytest.fixture
def logged_in_page(page, live_server, client_logged_in, settings, console_errors):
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
    page.on("dialog", lambda dialog: dialog.accept())  # hx-confirm prompts
    return page


@pytest.fixture
def png_file(tmp_path) -> str:
    """Path of a small valid PNG."""
    path = tmp_path / "pixel.png"
    buffer = BytesIO()
    Image.new("RGB", (32, 24), (200, 40, 40)).save(buffer, format="PNG")
    path.write_bytes(buffer.getvalue())
    return str(path)
