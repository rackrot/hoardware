"""Settings entrypoint (config.settings), assembled with django-split-settings."""

from split_settings.tools import include, optional

include(
    "base.py",
    "environment.py",
    # Git-ignored personal overrides.
    optional("local.py"),
)
