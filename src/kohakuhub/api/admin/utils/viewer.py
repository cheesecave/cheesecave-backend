"""Run the database viewer's queries on the viewer's own read-only connection (CC-SEC-03).

The application's connection is a superuser's and must never run what an administrator types: the viewer uses
``CHEESE_CAVE_DATABASE_VIEWER_URL``, a role with SELECT on the columns of ``viewer_policy`` only. Each query runs in a
read-only transaction with a statement timeout and is rolled back, and at most ``ROW_LIMIT`` rows leave the server.
Without the URL the viewer answers 503. A role that is not provably the restricted viewer (a superuser, a role with a
predefined read or write privilege, a role that owns tables, or a role that can read a denied table or column) is
refused, so the check fails closed.
"""

import sqlite3
import time

import psycopg2

from kohakuhub import config as app_config
from kohakuhub.api.admin.utils.viewer_policy import (
    ALLOWED_SQLITE_FUNCTIONS,
    DENIED_COLUMNS,
    DENIED_TABLES,
    PRIVILEGED_PREDEFINED_ROLES,
    application_tables,
    is_readable,
)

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


def _refuse_unless_restricted(cursor) -> None:
    """Fail closed: the viewer's role must hold no privilege that reaches beyond its column grants."""
    refuse = ViewerUnavailable("The viewer's database role is not a read-only role; refusing to run queries as it")
    cursor.execute("SELECT rolsuper, rolbypassrls, current_user FROM pg_roles WHERE rolname = current_user")
    rolsuper, rolbypassrls, user = cursor.fetchone()
    if rolsuper:
        raise ViewerUnavailable("The viewer's database role is a superuser; refusing to run queries as one")
    if rolbypassrls:
        raise refuse
    for role in PRIVILEGED_PREDEFINED_ROLES:
        cursor.execute("SELECT pg_has_role(current_user, %s, 'MEMBER')", (role,))
        if cursor.fetchone()[0]:
            raise refuse
    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user))"
    )
    if cursor.fetchone()[0]:
        raise refuse
    for table in DENIED_TABLES:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))
        if cursor.fetchone()[0]:
            cursor.execute("SELECT has_table_privilege(current_user, %s, 'SELECT')", (f"public.{table}",))
            if cursor.fetchone()[0]:
                raise refuse
    for table, column in DENIED_COLUMNS:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))
        if cursor.fetchone()[0]:
            cursor.execute("SELECT has_column_privilege(current_user, %s, %s, 'SELECT')", (f"public.{table}", column))
            if cursor.fetchone()[0]:
                raise refuse


def _postgres(url: str, sql: str) -> tuple[list[str], list[tuple]]:
    conn = psycopg2.connect(url, connect_timeout=5)
    try:
        cursor = conn.cursor()
        # Must be the first statement of the transaction: nothing in it can write
        cursor.execute("SET TRANSACTION READ ONLY")
        _refuse_unless_restricted(cursor)
        cursor.execute(f"SET LOCAL statement_timeout = {int(TIMEOUT_MS)}")
        # A server-side cursor: only the rows fetched here leave the server, not the whole result
        named = conn.cursor(name="viewer")
        named.execute(sql)
        # The description of a server-side cursor is known once rows have been fetched
        rows = named.fetchmany(ROW_LIMIT)
        columns = [description[0] for description in named.description] if named.description else []
        return columns, rows
    finally:
        conn.rollback()
        conn.close()


def _sqlite_authorizer(action, arg1, arg2, _database, _source):
    """SQLite has no column grants: the policy is applied to every read, and everything not named is refused.

    Reads are allowed on the application's own tables and columns the policy does not deny. Functions are allowed by
    name. Any write, schema change, PRAGMA, ATTACH, catalogue table (sqlite_*), or virtual table is refused.
    """
    if action == sqlite3.SQLITE_READ:
        if arg1 in application_tables() and is_readable(arg1, arg2):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_OK if str(arg2).lower() in ALLOWED_SQLITE_FUNCTIONS else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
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
