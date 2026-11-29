"""Run the database viewer's queries on the viewer's own read-only connection (CC-SEC-03).

The application's connection is a superuser's and must never run what an administrator types: the viewer uses
``CHEESE_CAVE_DATABASE_VIEWER_URL``, a role with SELECT on the columns of ``viewer_policy`` only. Each query runs in a
read-only transaction with a statement timeout and is rolled back. Without the URL the viewer answers 503; a role that
is a superuser is refused.
"""

import sqlite3
import time

import psycopg2

from kohakuhub.api.admin.utils.viewer_policy import is_readable
from kohakuhub import config as app_config

ROW_LIMIT = 1000
TIMEOUT_MS = 10_000


class ViewerUnavailable(Exception):
    """The viewer cannot answer (not configured, or its role is not a read-only role)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def run_viewer_query(sql: str) -> tuple[list[str], list[tuple]]:
    """Run ``sql`` as the viewer. Returns ``(column names, rows)``; raises ``ViewerUnavailable`` or a driver error."""
    url = app_config.cfg.app.database_viewer_url
    if not url:
        raise ViewerUnavailable(
            "The database viewer is not configured (set CHEESE_CAVE_DATABASE_VIEWER_URL to a read-only role)"
        )
    if url.startswith("postgresql"):
        return _postgres(url, sql)
    return _sqlite(url, sql)


def _postgres(url: str, sql: str) -> tuple[list[str], list[tuple]]:
    conn = psycopg2.connect(url, connect_timeout=5)
    try:
        cursor = conn.cursor()
        # Must be the first statement of the transaction: nothing in it can write
        cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if cursor.fetchone()[0]:
            raise ViewerUnavailable(
                "The viewer's database role is a superuser; refusing to run queries as one"
            )
        cursor.execute(f"SET LOCAL statement_timeout = {int(TIMEOUT_MS)}")
        cursor.execute(sql)
        columns = [description[0] for description in cursor.description] if cursor.description else []
        return columns, cursor.fetchmany(ROW_LIMIT)
    finally:
        conn.rollback()
        conn.close()


def _sqlite_authorizer(action, arg1, arg2, _database, _source):
    """SQLite has no column grants: every read of a column is checked against the same policy as PostgreSQL's grants.

    Only reads (and the functions and the SELECT that use them) are allowed; any write, schema change, PRAGMA or ATTACH
    is refused, whatever the statement looks like.
    """
    if action == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if is_readable(arg1, arg2) else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _sqlite(url: str, sql: str) -> tuple[list[str], list[tuple]]:
    path = url.split("sqlite:///", 1)[-1]
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.set_authorizer(_sqlite_authorizer)
    deadline = time.monotonic() + TIMEOUT_MS / 1000
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    try:
        cursor = conn.execute(sql)
        columns = [description[0] for description in cursor.description] if cursor.description else []
        return columns, cursor.fetchmany(ROW_LIMIT)
    finally:
        conn.close()
