"""What the database viewer's role may read (CC-SEC-03). The policy is the one place that names credential tables and
columns; every credential-looking field of every model must be covered by it, so a new credential column cannot be
readable by the viewer by default."""

import re

from kohakuhub.db import BaseModel

CREDENTIAL_LIKE = re.compile(r"password|token|secret|hash|session|encrypted|lease|key", re.IGNORECASE)


def _tables_and_fields():
    for model in BaseModel.__subclasses__():
        table = model._meta.table_name
        for field in model._meta.sorted_fields:
            yield table, field.column_name


def test_every_credential_looking_field_is_covered_by_the_viewer_policy():
    from kohakuhub.api.admin.utils.viewer_policy import is_readable

    uncovered = [
        f"{table}.{column}"
        for table, column in _tables_and_fields()
        if CREDENTIAL_LIKE.search(column) and is_readable(table, column)
    ]
    # A column that is only a key name or a public key is not a secret; list the reviewed exceptions here.
    reviewed_non_secret = {"sshkey.key_type", "sshkey.public_key", "repository_facet.key", "lfs_gc_state.key",
                           "admin_auth_client.client_key", "dailyrepostats.download_sessions", "background_task.dedupe_key",
                           "stagingupload.storage_key", "repository_metadata.lease_until"}  # a timestamp; the token itself is denied
    assert sorted(set(uncovered) - reviewed_non_secret) == []


def test_password_hash_and_token_hash_are_not_readable():
    from kohakuhub.api.admin.utils.viewer_policy import is_readable

    assert not is_readable("user", "password_hash")
    assert not is_readable("token", "token_hash")
    assert not is_readable("session", "secret")
    assert not is_readable("userexternaltoken", "encrypted_token")
    assert is_readable("user", "username")
    assert is_readable("repository", "name")


def test_the_grants_name_only_readable_columns():
    from kohakuhub.api.admin.utils.viewer_policy import grant_statements

    statements = grant_statements("kohaku_viewer", [("user", ["id", "username", "password_hash"]), ("token", ["id", "token_hash"])])
    text = "\n".join(statements)
    assert 'GRANT SELECT ("id", "username") ON "user" TO "kohaku_viewer";' in text
    assert "password_hash" not in text
    assert "token_hash" not in text
    assert 'ON "token"' not in text


def test_the_sqlite_authorizer_refuses_every_action_it_does_not_name():
    """Fail closed: a PRAGMA, ATTACH or write action is refused by the authorizer itself, whatever reaches it (CC-SEC-03)."""
    import sqlite3

    from kohakuhub.api.admin.utils.viewer import _sqlite_authorizer

    assert _sqlite_authorizer(sqlite3.SQLITE_PRAGMA, "table_info", "user", None, None) == sqlite3.SQLITE_DENY
    assert _sqlite_authorizer(sqlite3.SQLITE_ATTACH, "/tmp/other.db", None, None, None) == sqlite3.SQLITE_DENY
    assert _sqlite_authorizer(sqlite3.SQLITE_INSERT, "user", None, None, None) == sqlite3.SQLITE_DENY
    assert _sqlite_authorizer(sqlite3.SQLITE_SELECT, None, None, None, None) == sqlite3.SQLITE_OK
