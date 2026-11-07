import pytest
from django.contrib.auth import get_user_model
from django.test import Client


@pytest.fixture(autouse=True)
def _media_root(settings, tmp_path) -> None:
    """Keep uploads out of the repo's media/ directory."""
    settings.MEDIA_ROOT = tmp_path / "media"


@pytest.fixture
def user(db):
    return get_user_model().objects.create_user("maker", password="pw")  # noqa: S106


@pytest.fixture
def client_logged_in(client: Client, user) -> Client:
    client.force_login(user)
    return client
