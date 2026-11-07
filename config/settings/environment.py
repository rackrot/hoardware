"""Environment-driven overrides: secrets and deployment switches."""

import os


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

DATABASES["default"]["NAME"] = BASE_DIR / os.environ.get(  # noqa: F821
    "DJANGO_DB_NAME",
    DB_NAME,  # noqa: F821
)
