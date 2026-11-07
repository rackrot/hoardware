import os

# Playwright's sync API runs an event loop in the test thread, which makes Django's
# async-safety guard reject ORM/DB setup done by the live_server fixture.
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
