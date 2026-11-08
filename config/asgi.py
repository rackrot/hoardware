"""
ASGI config for config project.

It exposes the ASGI callable as a module-level variable named ``application``:
``/mcp`` is served by the MCP app, everything else by Django. ``runserver`` is
WSGI and has no ``/mcp``; run ``uvicorn config.asgi:application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.1/howto/deployment/asgi/
"""

import os

from django.conf import settings
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

django_app = get_asgi_application()

from accounts.tokens import verify  # noqa: E402  (needs Django set up first)
from mcp_endpoint.asgi import build_app  # noqa: E402

if settings.DEBUG:
    django_app = ASGIStaticFilesHandler(django_app)

application = build_app(django_app, verify=verify)
