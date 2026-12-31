"""API token creation, verification and revocation (docs/PLAN.md 2.2)."""

import hashlib
import hmac
import secrets
import string
from datetime import datetime, timedelta

from django.utils import timezone

from accounts.models import ApiToken
from audit.context import ActorContext

PREFIX_LENGTH = 8
SECRET_LENGTH = 43  # token_urlsafe(32) yields 43 characters
LAST_USED_THROTTLE = timedelta(minutes=1)
# No "_" in the prefix, so the token splits unambiguously (the secret may contain "_").
_PREFIX_ALPHABET = string.ascii_letters + string.digits


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def create_token(
    user,
    name: str,
    read_only: bool = False,
    expires_at: datetime | None = None,
) -> tuple[ApiToken, str]:
    """Create a token and return it with the raw secret, which is never stored."""
    while True:
        prefix = "".join(secrets.choice(_PREFIX_ALPHABET) for _ in range(PREFIX_LENGTH))
        if not ApiToken.objects.filter(prefix=prefix).exists():
            break
    raw = f"hw_{prefix}_{secrets.token_urlsafe(32)}"
    token = ApiToken.objects.create(
        user=user,
        name=name,
        prefix=prefix,
        key_hash=_hash(raw),
        read_only=read_only,
        expires_at=expires_at,
    )
    return token, raw


def verify(raw: str) -> ActorContext | None:
    """Return the actor for a valid token string, else None."""
    parts = raw.split("_", 2) if isinstance(raw, str) else []
    if len(parts) != 3 or parts[0] != "hw":
        return None
    _, prefix, secret = parts
    if len(prefix) != PREFIX_LENGTH or len(secret) != SECRET_LENGTH:
        return None
    token = ApiToken.objects.select_related("user").filter(prefix=prefix).first()
    if token is None or not hmac.compare_digest(token.key_hash, _hash(raw)):
        return None
    return actor_for(token)


def actor_for(token: ApiToken) -> ActorContext | None:
    """The actor for a token row (`select_related("user")`), else None if the token is
    revoked or expired or its user inactive. Counts as a use of the token."""
    now = timezone.now()
    if token.revoked_at is not None or not token.user.is_active:
        return None
    if token.expires_at is not None and token.expires_at <= now:
        return None
    ApiToken.objects.filter(pk=token.pk).exclude(
        last_used_at__gt=now - LAST_USED_THROTTLE
    ).update(last_used_at=now)
    return ActorContext(
        user_id=token.user_id,
        username=token.user.get_username(),
        token_id=token.pk,
        token_name=token.name,
        source="mcp",
        read_only=token.read_only,
    )


def revoke(token: ApiToken) -> None:
    ApiToken.objects.filter(pk=token.pk, revoked_at__isnull=True).update(
        revoked_at=timezone.now()
    )
