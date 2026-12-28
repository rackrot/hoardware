"""The PostgreSQL write lock (config/postgresql/base.py)."""

import pytest
from django.db import OperationalError, connection, transaction
from django.urls import reverse

from audit.models import AuditEvent
from config.postgresql import base
from inventory.models import Category
from inventory.services import catalog
from mcp_endpoint.tools.common import to_tool_error

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "postgresql", reason="SQLite has its own write lock"
    ),
]


def test_lock_timeout_is_a_busy_database_and_leaves_the_connection_usable(
    client_logged_in, monkeypatch
) -> None:
    catalog.create_category("Before")
    event = AuditEvent.objects.get()
    holder = connection.copy()
    holder.set_autocommit(False)  # takes the write lock
    try:
        monkeypatch.setattr(base, "LOCK_TIMEOUT", "100ms")
        with pytest.raises(OperationalError) as error, transaction.atomic():
            pass
        assert "busy" in str(to_tool_error(error.value))
        response = client_logged_in.post(reverse("audit:undo", args=[event.pk]))
        assert response.status_code == 503
        assert connection.get_autocommit()
        assert Category.objects.count() == 1  # not stuck in an aborted transaction
    finally:
        holder.rollback()
        holder.close()
    catalog.create_category("After")
    assert Category.objects.count() == 2
