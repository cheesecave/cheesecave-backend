"""What the database viewer's role may read (CC-SEC-03).

The viewer runs its queries as a PostgreSQL role that has SELECT on the columns below and nothing else: no writes, no
server-side file or program functions (those need a predefined role this one is not in), and no credential columns.
The policy lives here once, so the role script (scripts/viewer_role.py) and the tests make the same role.

A new table or column is readable by the viewer only if it is not listed as denied here; a test fails when a
credential-looking column of any model is readable, so a new secret cannot leak by default.
"""

# Tables that hold credentials or secrets: no column of them is readable.
DENIED_TABLES = frozenset(
    {
        "admin_session",
        "admin_auth_client",
        "password_reset_token",
        "emailverification",
        "session",
        "token",
        "userexternaltoken",
        "invitation",
        "fallbacksource",
        "confirmationtoken",
        "downloadsession",
        "branch_commit_lock",
    }
)

# Single columns that hold a secret, in tables that are otherwise readable.
DENIED_COLUMNS = frozenset(
    {
        ("user", "password_hash"),
        ("repository_metadata", "lease_token"),
    }
)


def is_readable(table: str, column: str) -> bool:
    """Whether the viewer's role may read ``table.column``."""
    return table not in DENIED_TABLES and (table, column) not in DENIED_COLUMNS


def grant_statements(role: str, table_columns) -> list[str]:
    """``GRANT SELECT`` statements for ``role`` on the readable columns of each ``(table, [columns])``."""
    statements = []
    for table, columns in table_columns:
        readable = [column for column in columns if is_readable(table, column)]
        if readable:
            names = ", ".join(f'"{column}"' for column in readable)
            statements.append(f'GRANT SELECT ({names}) ON "{table}" TO "{role}";')
    return statements


def viewer_role_sql(role: str, cursor) -> str:
    """The SQL that makes ``role`` a read-only viewer of the current database, from its actual tables and columns.

    ``cursor`` is a connection cursor of a role that may read the catalogue (the owner of the schema).
    """
    cursor.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
    )
    grouped: dict[str, list[str]] = {}
    for table, column in cursor.fetchall():
        grouped.setdefault(table, []).append(column)
    cursor.execute("SELECT current_database()")
    database = cursor.fetchone()[0]
    lines = [
        f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}";',
        f'GRANT CONNECT ON DATABASE "{database}" TO "{role}";',
        f'GRANT USAGE ON SCHEMA public TO "{role}";',
    ]
    lines += grant_statements(role, grouped.items())
    return "\n".join(lines)


# Functions a viewer query may call on SQLite. Everything else (load_extension, the fileio and dbstat helpers, ...) is
# refused by the authorizer.
ALLOWED_SQLITE_FUNCTIONS = frozenset(
    {
        "abs", "avg", "coalesce", "count", "date", "datetime", "format", "group_concat", "hex", "ifnull", "instr",
        "julianday", "length", "like", "lower", "ltrim", "max", "min", "nullif", "printf", "quote", "replace", "round",
        "rtrim", "strftime", "substr", "substring", "sum", "time", "total", "trim", "typeof", "upper", "glob",
        "unixepoch", "iif", "cast",
    }
)


def application_tables() -> frozenset:
    """The tables of the application's models (the only tables the viewer reads on SQLite)."""
    from kohakuhub.db import BaseModel

    return frozenset(model._meta.table_name for model in BaseModel.__subclasses__())


# Predefined PostgreSQL roles that let a role read or write beyond its grants. A viewer role holding any of them is
# refused: the column policy does not bind them.
PRIVILEGED_PREDEFINED_ROLES = (
    "pg_read_all_data",
    "pg_write_all_data",
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
)
