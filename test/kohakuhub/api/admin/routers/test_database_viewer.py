"""The database viewer answers through its own read-only role (CC-SEC-03): a data-changing statement, a server-side
file function, a whole-row expression, a long query, a superuser role and an unset role each get the answer the
viewer promises. The PostgreSQL cases run only against PostgreSQL."""

import time

import pytest

from kohakuhub.config import cfg
from test.kohakuhub.support.db import postgres_configured

needs_postgres = pytest.mark.skipif(not postgres_configured(), reason="the viewer role is a PostgreSQL role")


@pytest.fixture
def viewer_role(monkeypatch):
    """Create the viewer's role with the grants from the policy and point the viewer at it."""
    from test.kohakuhub.support.viewer import create_viewer_role

    url = create_viewer_role()
    monkeypatch.setattr(cfg.app, "database_viewer_url", url)
    return url


async def test_without_a_viewer_role_the_viewer_answers_503(admin_client, monkeypatch):
    monkeypatch.setattr(cfg.app, "database_viewer_url", None)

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

    monkeypatch.setattr(cfg.app, "database_viewer_url", superuser_url())

    response = await admin_client.post("/admin/api/database/query", json={"sql": "SELECT 1"})

    assert response.status_code == 503
    assert "superuser" in response.json()["detail"]["error"]


@needs_postgres
async def test_the_shipped_templates_run_on_postgres(admin_client, viewer_role):
    templates = (await admin_client.get("/admin/api/database/templates")).json()["templates"]

    for template in templates:
        response = await admin_client.post("/admin/api/database/query", json={"sql": template["sql"]})
        assert response.status_code == 200, (template["name"], response.text)
