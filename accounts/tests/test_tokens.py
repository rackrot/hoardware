from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from accounts import tokens
from accounts.models import ApiToken


def test_valid_token_yields_actor_context(user) -> None:
    token, raw = tokens.create_token(user, "cli", read_only=True)

    ctx = tokens.verify(raw)

    assert ctx is not None
    assert (ctx.user_id, ctx.username, ctx.token_id, ctx.token_name) == (
        user.pk,
        "maker",
        token.pk,
        "cli",
    )
    assert ctx.source == "mcp"
    assert ctx.read_only is True


def test_secret_is_not_stored(user) -> None:
    token, raw = tokens.create_token(user, "cli")
    secret = raw.split("_", 2)[2]

    row = ApiToken.objects.values().get(pk=token.pk)

    assert raw not in row.values()
    assert not any(secret in str(v) for v in row.values())


def test_wrong_secret_is_rejected(user) -> None:
    token, raw = tokens.create_token(user, "cli")
    forged = f"hw_{token.prefix}_{'x' * tokens.SECRET_LENGTH}"

    assert tokens.verify(forged) is None


@pytest.mark.parametrize(
    "raw", ["", "garbage", "hw_", "hw_abc_def", "xx_abcdefgh_" + "a" * 43, None]
)
def test_malformed_string_is_rejected(db, raw) -> None:
    assert tokens.verify(raw) is None


def test_revoked_token_is_rejected(user) -> None:
    token, raw = tokens.create_token(user, "cli")

    tokens.revoke(token)

    assert tokens.verify(raw) is None


def test_expired_token_is_rejected(user) -> None:
    _, raw = tokens.create_token(
        user, "cli", expires_at=timezone.now() - timedelta(seconds=1)
    )

    assert tokens.verify(raw) is None


def test_future_expiry_is_accepted(user) -> None:
    _, raw = tokens.create_token(
        user, "cli", expires_at=timezone.now() + timedelta(days=1)
    )

    assert tokens.verify(raw) is not None


def test_inactive_user_is_rejected(user) -> None:
    _, raw = tokens.create_token(user, "cli")
    user.is_active = False
    user.save()

    assert tokens.verify(raw) is None


def test_last_used_is_throttled_to_once_a_minute(user) -> None:
    token, raw = tokens.create_token(user, "cli")

    tokens.verify(raw)
    first = ApiToken.objects.get(pk=token.pk).last_used_at
    tokens.verify(raw)
    assert ApiToken.objects.get(pk=token.pk).last_used_at == first

    ApiToken.objects.filter(pk=token.pk).update(
        last_used_at=timezone.now() - timedelta(minutes=2)
    )
    tokens.verify(raw)
    assert ApiToken.objects.get(pk=token.pk).last_used_at > first - timedelta(minutes=1)
    assert ApiToken.objects.get(pk=token.pk).last_used_at > first


def test_create_view_shows_secret_once_and_it_verifies(
    client_logged_in: Client, user
) -> None:
    response = client_logged_in.post(
        "/accounts/tokens/", {"name": "laptop", "read_only": "on"}
    )

    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    raw = response.context["new_secret"]
    ctx = tokens.verify(raw)
    assert ctx is not None and ctx.read_only is True
    assert raw not in client_logged_in.get("/accounts/tokens/").content.decode()


def test_connect_command_uses_the_public_url_and_a_new_token(
    client_logged_in: Client, settings
) -> None:
    settings.HOARDWARE_BASE_URL = "https://inv.example/"

    before = client_logged_in.get("/accounts/tokens/").content.decode()
    response = client_logged_in.post("/accounts/tokens/", {"name": "laptop"})

    command = "claude mcp add --transport http hoardware https://inv.example/mcp"
    assert command in before and "Authorization: Bearer YOUR_TOKEN" in before
    raw = response.context["new_secret"]
    assert f"Authorization: Bearer {raw}" in response.content.decode()


def test_create_view_rejects_past_expiry(client_logged_in: Client) -> None:
    yesterday = timezone.localdate() - timedelta(days=1)

    response = client_logged_in.post(
        "/accounts/tokens/", {"name": "x", "expires_on": yesterday.isoformat()}
    )

    assert response.status_code == 400
    assert not ApiToken.objects.exists()


def test_revoke_asks_for_confirmation_first(client_logged_in: Client, user) -> None:
    token, raw = tokens.create_token(user, "cli")
    url = f"/accounts/tokens/{token.pk}/revoke/"

    listing = client_logged_in.get("/accounts/tokens/").content.decode()
    confirm = client_logged_in.get(url)

    assert f'action="{url}"' not in listing  # the list cannot revoke in one step
    assert confirm.status_code == 200
    assert f'action="{url}"' in confirm.content.decode()
    assert tokens.verify(raw) is not None


def test_revoke_view_revokes_own_token(client_logged_in: Client, user) -> None:
    token, raw = tokens.create_token(user, "cli")

    response = client_logged_in.post(f"/accounts/tokens/{token.pk}/revoke/")

    assert response.status_code == 302
    assert tokens.verify(raw) is None


def test_other_users_token_cannot_be_revoked(client_logged_in: Client, db) -> None:
    other = get_user_model().objects.create_user("other", password="pw")  # noqa: S106
    token, raw = tokens.create_token(other, "theirs")

    url = f"/accounts/tokens/{token.pk}/revoke/"
    assert client_logged_in.get(url).status_code == 404
    response = client_logged_in.post(url)

    assert response.status_code == 404
    assert tokens.verify(raw) is not None


def test_list_shows_only_own_tokens(client_logged_in: Client, user) -> None:
    other = get_user_model().objects.create_user("other", password="pw")  # noqa: S106
    mine, _ = tokens.create_token(user, "mine")
    tokens.create_token(other, "theirs")

    listed = client_logged_in.get("/accounts/tokens/").context["tokens"]

    assert list(listed) == [mine]


def test_token_views_require_login(client: Client, db) -> None:
    assert client.get("/accounts/tokens/").status_code == 302
    assert client.post("/accounts/tokens/1/revoke/").status_code == 302


def test_admin_is_fully_read_only(admin_client: Client, admin_user) -> None:
    token, _ = tokens.create_token(admin_user, "cli")
    change_url = f"/admin/accounts/apitoken/{token.pk}/change/"

    assert admin_client.get("/admin/accounts/apitoken/add/").status_code == 403
    assert admin_client.post(change_url, {"name": "renamed"}).status_code == 403
    assert (
        admin_client.post(
            change_url.replace("change", "delete"), {"post": "yes"}
        ).status_code
        == 403
    )
    token.refresh_from_db()
    assert token.name == "cli"


def test_lone_surrogate_secret_is_rejected_not_raised(user) -> None:
    token, _ = tokens.create_token(user, "t")

    assert (
        tokens.verify(f"hw_{token.prefix}_" + "\ud800" * tokens.SECRET_LENGTH) is None
    )


def test_admin_can_delete_a_user_who_has_a_token(admin_client: Client, user) -> None:
    tokens.create_token(user, "old laptop")

    response = admin_client.post(f"/admin/auth/user/{user.pk}/delete/", {"post": "yes"})

    assert response.status_code == 302
    assert not get_user_model().objects.filter(pk=user.pk).exists()
    assert not ApiToken.objects.exists()
