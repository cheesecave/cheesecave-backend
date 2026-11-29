"""Helpers for the database viewer tests on PostgreSQL: the viewer role, made the way scripts/viewer_role.py makes it."""

import secrets
from urllib.parse import urlparse, urlunparse

import psycopg2

from kohakuhub.envnames import env_or

VIEWER_ROLE = "kohaku_viewer_test"


def superuser_url() -> str:
    return env_or("DATABASE_URL", "")


def create_viewer_role(extra_roles=(), bypassrls=False, owned_table=False, extra_grants=()) -> str:
    from kohakuhub.api.admin.utils.viewer_policy import viewer_role_sql

    password = secrets.token_hex(16)
    admin = psycopg2.connect(superuser_url())
    admin.autocommit = True
    try:
        cursor = admin.cursor()
        if _role_exists(cursor):
            cursor.execute(f'DROP OWNED BY "{VIEWER_ROLE}"')
            cursor.execute(f'DROP ROLE "{VIEWER_ROLE}"')
        cursor.execute(f"CREATE ROLE \"{VIEWER_ROLE}\" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{password}'" + (" BYPASSRLS" if bypassrls else ""))
        cursor.execute(viewer_role_sql(VIEWER_ROLE, cursor))
        for role in extra_roles:
            cursor.execute(f'GRANT "{role}" TO "{VIEWER_ROLE}"')
        if owned_table:
            cursor.execute(f'CREATE TABLE IF NOT EXISTS public.viewer_owned_probe (id integer)')
            cursor.execute(f'ALTER TABLE public.viewer_owned_probe OWNER TO "{VIEWER_ROLE}"')
        for grant in extra_grants:
            cursor.execute(grant.replace("ROLE", f'"{VIEWER_ROLE}"'))
    finally:
        admin.close()
    parsed = urlparse(superuser_url())
    netloc = f"{VIEWER_ROLE}:{password}@{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
    return urlunparse(parsed._replace(netloc=netloc))


def _role_exists(cursor) -> bool:
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (VIEWER_ROLE,))
    return cursor.fetchone() is not None


def running_settings():
    """The configuration of the running application (the test bootstrap reloads kohakuhub modules)."""
    import sys

    return sys.modules["kohakuhub.config"].cfg


def configure_viewer(monkeypatch) -> str:
    """Point the viewer at a read-only role (PostgreSQL) or at the test's SQLite file (SQLite). Returns the URL."""
    settings = running_settings()
    if superuser_url().startswith("postgresql"):
        url = create_viewer_role()
    else:
        url = settings.app.database_url
    monkeypatch.setattr(settings.app, "database_viewer_url", url)
    return url
