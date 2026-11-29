"""The database viewer answers through its own read-only role (CC-SEC-03): a data-changing statement, a server-side
file function, a whole-row expression, a long query, a superuser role and an unset role each get the answer the
viewer promises. The PostgreSQL cases run only against PostgreSQL."""

import time

import pytest

from test.kohakuhub.support.db import postgres_configured
from test.kohakuhub.support.viewer import configure_viewer, running_settings

needs_postgres = pytest.mark.skipif(not postgres_configured(), reason="the viewer role is a PostgreSQL role")


@pytest.fixture
def viewer_role(monkeypatch):
    """The viewer's role with the grants from the policy, the viewer pointed at it."""
    return configure_viewer(monkeypatch)


async def test_without_a_viewer_role_the_viewer_answers_503(admin_client, monkeypatch):
    monkeypatch.setattr(running_settings().app, "database_viewer_url", None)

    response = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT 1"})

    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]["error"]


@needs_postgres
async def test_a_data_changing_statement_is_refused_and_changes_nothing(admin_client, viewer_role):
    before = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": 'SELECT username, bio FROM "user" WHERE username = \'owner\';'},
    )
    assert before.status_code == 200, before.text
    original_bio = before.json()["rows"][0]["bio"]

    response = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": 'WITH changed AS (UPDATE "user" SET bio = \'changed by the viewer\' WHERE username = \'owner\' RETURNING username) SELECT * FROM changed;'},
    )
    assert response.status_code == 400, response.text

    after = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": 'SELECT username, bio FROM "user" WHERE username = \'owner\';'},
    )
    assert after.json()["rows"][0]["bio"] == original_bio


@needs_postgres
async def test_a_server_side_file_function_is_refused(admin_client, viewer_role):
    response = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": "SELECT pg_read_file('/etc/hostname') AS content;"},
    )

    assert response.status_code == 400
    assert "permission denied" in response.json()["detail"]["error"].lower()


@needs_postgres
async def test_a_whole_row_expression_does_not_return_the_password_hash(admin_client, viewer_role):
    response = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": 'SELECT to_json(u) AS whole_row FROM "user" u WHERE u.username = \'owner\';'},
    )

    if response.status_code == 200:
        assert "password_hash" not in str(response.json()["rows"])
    else:
        assert response.status_code == 400


@needs_postgres
async def test_a_long_query_is_stopped_by_the_timeout(admin_client, viewer_role):
    started = time.monotonic()

    response = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": "SELECT pg_sleep(30);"},
    )

    assert response.status_code == 400
    assert time.monotonic() - started < 20


@needs_postgres
async def test_the_superuser_role_is_refused(admin_client, monkeypatch):
    from test.kohakuhub.support.viewer import superuser_url

    monkeypatch.setattr(running_settings().app, "database_viewer_url", superuser_url())

    response = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT 1"})

    assert response.status_code == 503
    assert "superuser" in response.json()["detail"]["error"]


@needs_postgres
async def test_the_shipped_templates_run_on_postgres(admin_client, viewer_role):
    templates = (await admin_client.get("/admin/api/database/templates")).json()["templates"]

    for template in templates:
        response = await admin_client.post("/admin/api/database/query", json={"sql": template["sql"]})
        assert response.status_code == 200, (template["name"], response.text)


async def test_on_sqlite_the_viewer_cannot_read_a_credential_column_or_write(admin_client, monkeypatch):
    """SQLite has no column grants: the viewer's own authorizer applies the same policy (CC-SEC-03)."""
    if postgres_configured():
        pytest.skip("SQLite viewer case")
    configure_viewer(monkeypatch)

    refused = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT password_hash FROM \"user\""})
    assert refused.status_code == 400
    token_read = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT token_hash FROM token"})
    assert token_read.status_code == 400
    write = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": "WITH changed AS (UPDATE \"user\" SET bio = 'x' RETURNING username) SELECT * FROM changed"},
    )
    assert write.status_code == 400


async def test_on_sqlite_the_page_level_and_catalogue_tables_are_refused(admin_client, monkeypatch):
    """sqlite_dbpage reads raw database pages, so it would bypass the column policy; sqlite_master and dbstat are not
    application tables either. The viewer reads application tables only (CC-SEC-03, review)."""
    if postgres_configured():
        pytest.skip("SQLite viewer case")
    configure_viewer(monkeypatch)
    for sql in (
        "SELECT instr(data, 'x') FROM sqlite_dbpage",
        "SELECT name FROM sqlite_master",
        "SELECT count(*) FROM dbstat",
    ):
        response = await admin_client.post("/admin/api/database/query", json={"sql": sql})
        assert response.status_code == 400, (sql, response.text)


async def test_on_sqlite_only_the_listed_functions_run(admin_client, monkeypatch):
    if postgres_configured():
        pytest.skip("SQLite viewer case")
    configure_viewer(monkeypatch)
    refused = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT load_extension('libx')"})
    assert refused.status_code == 400
    allowed = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT abs(-3) AS n"})
    assert allowed.status_code == 200
    assert allowed.json()["rows"][0]["n"] == 3


@needs_postgres
async def test_a_role_with_a_predefined_read_privilege_is_refused(admin_client, monkeypatch):
    """pg_read_all_data reads every table, the deny-list does not apply to it: the viewer refuses such a role."""
    from test.kohakuhub.support.viewer import create_viewer_role

    url = create_viewer_role(extra_roles=["pg_read_all_data"])
    monkeypatch.setattr(running_settings().app, "database_viewer_url", url)

    response = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT 1"})

    assert response.status_code == 503
    assert "not a read-only role" in response.json()["detail"]["error"]


@needs_postgres
async def test_a_large_result_is_cut_at_the_row_limit(admin_client, viewer_role):
    response = await admin_client.post(
        "/admin/api/database/query",
        json={"sql": "SELECT generate_series(1, 5000) AS n"},
    )

    assert response.status_code == 200
    assert response.json()["count"] == 1000
    assert response.json()["truncated"] is True


async def _refused_as(admin_client, monkeypatch, **options):
    from test.kohakuhub.support.viewer import create_viewer_role

    url = create_viewer_role(**options)
    monkeypatch.setattr(running_settings().app, "database_viewer_url", url)
    return await admin_client.post("/admin/api/database/query", json={"sql": "SELECT 1"})


@needs_postgres
async def test_a_role_that_bypasses_row_security_is_refused(admin_client, monkeypatch):
    response = await _refused_as(admin_client, monkeypatch, bypassrls=True)

    assert response.status_code == 503
    assert "not a read-only role" in response.json()["detail"]["error"]


@needs_postgres
async def test_a_role_that_owns_a_table_is_refused(admin_client, monkeypatch):
    response = await _refused_as(admin_client, monkeypatch, owned_table=True)

    assert response.status_code == 503


@needs_postgres
async def test_a_role_that_can_read_a_credential_table_is_refused(admin_client, monkeypatch):
    response = await _refused_as(admin_client, monkeypatch, extra_grants=['GRANT SELECT ON "token" TO ROLE'])

    assert response.status_code == 503


@needs_postgres
async def test_a_role_that_can_read_a_credential_column_is_refused(admin_client, monkeypatch):
    response = await _refused_as(admin_client, monkeypatch, extra_grants=['GRANT SELECT ("password_hash") ON "user" TO ROLE'])

    assert response.status_code == 503
