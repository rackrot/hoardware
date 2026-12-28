"""Django's PostgreSQL backend with SQLite's write serialization (docs/PLAN.md 2.4).

The services assume what SQLite's IMMEDIATE mode gives them: every outermost
`transaction.atomic()` holds the one write lock from BEGIN, so read-check-write is safe.
Here a transaction-scoped advisory lock taken at BEGIN does the same.
"""

from django.db.backends.postgresql import base

# Any constant will do; advisory locks are scoped to one database.
WRITE_LOCK_KEY = 0x686F6172  # "hoar"
LOCK_TIMEOUT = "20s"  # the same as the SQLite `timeout` option


class DatabaseWrapper(base.DatabaseWrapper):
    def _set_autocommit(self, autocommit):
        super()._set_autocommit(autocommit)
        if autocommit:
            return
        try:
            with self.wrap_database_errors, self.connection.cursor() as cursor:
                # LOCAL: also bounds the row locks taken later in this transaction.
                cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [WRITE_LOCK_KEY])
        except BaseException:
            # Django does not know the transaction started, so it will not clean it up.
            self.connection.rollback()
            super()._set_autocommit(True)
            raise
