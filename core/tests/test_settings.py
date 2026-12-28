import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]


def _load_settings(
    code: str = "from config import settings; print(settings.DEBUG)", **env: str
) -> subprocess.CompletedProcess:
    clean = {
        k: v
        for k, v in os.environ.items()
        if k not in {"DJANGO_DEBUG", "DJANGO_SECRET_KEY"}
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        env=clean | env,
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cookies_are_secure_only_behind_an_https_base_url():
    code = "from config import settings as s; print(s.SESSION_COOKIE_SECURE, s.CSRF_COOKIE_SECURE)"
    for url, expected in [("https://h.example", "True True"), ("", "False False")]:
        result = _load_settings(code, DJANGO_DEBUG="true", HOARDWARE_BASE_URL=url)
        assert result.stdout.strip() == expected


def test_debug_defaults_off_and_requires_secret_key():
    result = _load_settings()
    assert result.returncode != 0
    assert "DJANGO_SECRET_KEY" in result.stderr


def test_debug_off_with_secret_key_loads():
    result = _load_settings(DJANGO_SECRET_KEY="x")  # noqa: S106
    assert result.stdout.strip() == "False"


def test_debug_opt_in_allows_dev_key():
    result = _load_settings(DJANGO_DEBUG="true")
    assert result.stdout.strip() == "True"
