"""Environment-driven overrides: secrets and deployment switches."""

import importlib.util
import os
import tomllib

from config.sentry import init_sentry


def env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def env_list(name: str, default: list[str]) -> list[str]:
    return [
        item.strip()
        for item in os.environ.get(name, ",".join(default)).split(",")
        if item.strip()
    ]


DEBUG = env_bool("DJANGO_DEBUG", DEBUG)  # noqa: F821

# In development WhiteNoise reads straight from app static dirs, so no collectstatic is needed.
# Outside DEBUG it serves only what collectstatic put in STATIC_ROOT.
WHITENOISE_USE_FINDERS = DEBUG
WHITENOISE_AUTOREFRESH = DEBUG

# The fallback key only exists so a fresh checkout runs; never use it outside development.
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if not DEBUG:
        raise RuntimeError("DJANGO_SECRET_KEY must be set when DJANGO_DEBUG is off.")
    SECRET_KEY = "dev-only-insecure-key-do-not-use-in-production"  # noqa: S105

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", ALLOWED_HOSTS)  # noqa: F821

# PostgreSQL when a host is given (production), otherwise the SQLite file from base.py.
if os.environ.get("DJANGO_DB_HOST"):
    DATABASES["default"] = {  # noqa: F821
        "ENGINE": "config.postgresql",
        **{
            key: os.environ.get(f"DJANGO_DB_{key}", "")
            for key in ("HOST", "PORT", "NAME", "USER", "PASSWORD")
        },
    }
else:
    DATABASES["default"]["NAME"] = BASE_DIR / os.environ.get(  # noqa: F821
        "DJANGO_DB_NAME",
        DB_NAME,  # noqa: F821
    )

HOARDWARE_BASE_URL = os.environ.get("HOARDWARE_BASE_URL", HOARDWARE_BASE_URL)  # noqa: F821
# TLS ends at the gateway; an https base URL means browsers only ever use https.
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = HOARDWARE_BASE_URL.startswith("https://")
HOARDWARE_CURRENCY = os.environ.get("HOARDWARE_CURRENCY", HOARDWARE_CURRENCY)  # noqa: F821

# Uploaded photos live here (outside STATIC_ROOT). There is deliberately no MEDIA_URL
# and no media route: photos are served only by authenticated views.
MEDIA_ROOT = BASE_DIR / os.environ.get("DJANGO_MEDIA_ROOT", "media")  # noqa: F821

# Photo limits (docs/PLAN.md 2.7), each overridable from an env var of the same name.
HOARDWARE_PHOTO_MAX_BYTES = int(
    os.environ.get("HOARDWARE_PHOTO_MAX_BYTES", 10 * 1024 * 1024)
)
HOARDWARE_PHOTO_MAX_SIDE = int(os.environ.get("HOARDWARE_PHOTO_MAX_SIDE", 8000))
HOARDWARE_PHOTO_MAX_PIXELS = int(
    os.environ.get("HOARDWARE_PHOTO_MAX_PIXELS", 50_000_000)
)
HOARDWARE_PHOTO_MAX_PER_PART = int(os.environ.get("HOARDWARE_PHOTO_MAX_PER_PART", 8))
HOARDWARE_PHOTO_STORE_SIDE = int(os.environ.get("HOARDWARE_PHOTO_STORE_SIDE", 2048))
HOARDWARE_PHOTO_THUMB_SIDE = int(os.environ.get("HOARDWARE_PHOTO_THUMB_SIDE", 320))
HOARDWARE_PHOTO_PURGE_DAYS = int(os.environ.get("HOARDWARE_PHOTO_PURGE_DAYS", 30))

# Error monitoring; a no-op without a DSN. The image does not install the project, so the
# default release is read from pyproject.toml.
SENTRY_RELEASE = (
    os.environ.get("SENTRY_RELEASE")
    or "hoardware@"
    + tomllib.loads(
        (BASE_DIR / "pyproject.toml").read_text()  # noqa: F821
    )["project"]["version"]
)
init_sentry(
    dsn=os.environ.get("SENTRY_DSN", ""),
    environment=os.environ.get("SENTRY_ENVIRONMENT", ""),
    release=SENTRY_RELEASE,
    traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.1")),
)

# Debug toolbar is a dev-only dependency; enable it only when installed.
if DEBUG and importlib.util.find_spec("debug_toolbar"):
    INSTALLED_APPS.append("debug_toolbar")  # noqa: F821
    MIDDLEWARE.insert(  # noqa: F821
        MIDDLEWARE.index("whitenoise.middleware.WhiteNoiseMiddleware") + 1,  # noqa: F821
        "debug_toolbar.middleware.DebugToolbarMiddleware",
    )
    INTERNAL_IPS = ["127.0.0.1"]
