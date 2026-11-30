"""``POST /api/validate/check-name`` must not tell who may not know that a private repository exists (CC-SEC-06).

The baseline has: user ``owner`` (public model ``demo-model``), organization ``acme-labs`` (private dataset
``private-dataset``; ``member`` is an admin of it, ``visitor`` a visitor), and ``outsider``, who belongs to nothing.

Before the fix the route needed no sign-in and compared the name against every repository, private ones included,
and answered with the exact name of the conflicting one.
"""

from kohakuhub.db import User
from test.kohakuhub.support.factories import make_repo, make_user

PRIVATE = {"namespace": "acme-labs", "type": "dataset"}


async def _check(client, name, **extra):
    return await client.post("/api/validate/check-name", json={"name": name, **extra})


def _answer(response):
    payload = response.json()
    return response.status_code, payload["available"], payload["conflict_with"], payload["message"]


# --- anonymous callers -------------------------------------------------------------------------------------------


async def test_an_anonymous_caller_is_not_answered_for_a_repository_name(client):
    for name in ("private-dataset", "PRIVATE_DATASET", "no-such-name"):
        response = await _check(client, name, **PRIVATE)
        assert response.status_code == 401, (name, response.text)
        assert "private-dataset" not in response.text.lower().replace("_", "-")


async def test_an_anonymous_caller_is_not_answered_for_an_account_name(client):
    for name in ("owner", "Owner", "acme-labs", "no-such-account"):
        response = await _check(client, name)
        assert response.status_code == 401, (name, response.text)


# --- signed in, but not allowed to create in that namespace ----------------------------------------------------------


async def test_a_caller_without_access_gets_one_answer_for_every_name(outsider_client):
    existing = await _check(outsider_client, "private-dataset", **PRIVATE)
    case_variant = await _check(outsider_client, "PRIVATE_DATASET", **PRIVATE)
    free = await _check(outsider_client, "no-such-name", **PRIVATE)
    absent_namespace = await _check(outsider_client, "no-such-name", namespace="no-such-org", type="dataset")

    answers = {_answer(r) for r in (existing, case_variant, free)}
    assert len(answers) == 1, answers
    status, available, conflict_with, message = answers.pop()
    assert (status, available, conflict_with) == (200, False, None)
    assert "private-dataset" not in message.lower().replace("_", "-")
    # and the namespace itself is not told apart either: one that does not exist is answered the same way
    assert _answer(absent_namespace)[1:3] == (False, None)
    assert _answer(absent_namespace)[3].replace("no-such-org", "acme-labs") == message


async def test_a_caller_without_access_does_not_learn_a_public_name_of_another_user_either(outsider_client):
    existing = await _check(outsider_client, "demo-model", namespace="owner", type="model")
    free = await _check(outsider_client, "no-such-name", namespace="owner", type="model")

    assert _answer(existing) == _answer(free)
    assert existing.json()["conflict_with"] is None


# --- callers who may create there keep the exact answer ----------------------------------------------------------


async def test_an_organization_admin_still_gets_the_exact_conflict(member_client):
    exact = (await _check(member_client, "private-dataset", **PRIVATE)).json()
    assert exact["available"] is False
    assert exact["conflict_with"] == "acme-labs/private-dataset"
    assert "already exists" in exact["message"]

    variant = (await _check(member_client, "PRIVATE_dataset", **PRIVATE)).json()
    assert variant["available"] is False
    assert variant["conflict_with"] == "acme-labs/private-dataset"
    assert "case-insensitive" in variant["message"]

    free = (await _check(member_client, "no-such-name", **PRIVATE)).json()
    assert free["available"] is True
    assert free["conflict_with"] is None


async def test_the_owner_still_gets_the_exact_conflict_in_their_own_namespace(owner_client):
    exact = (await _check(owner_client, "demo-model", namespace="owner", type="model")).json()
    assert (exact["available"], exact["conflict_with"]) == (False, "owner/demo-model")

    variant = (await _check(owner_client, "DEMO_MODEL", namespace="owner", type="model")).json()
    assert (variant["available"], variant["conflict_with"]) == (False, "owner/demo-model")

    free = (await _check(owner_client, "no-such-name", namespace="owner", type="model")).json()
    assert free["available"] is True


async def test_the_repository_type_is_part_of_the_name(owner_client):
    other_type = (await _check(owner_client, "demo-model", namespace="owner", type="dataset")).json()
    assert other_type["available"] is True


# --- account and organization names -------------------------------------------------------------------------------


async def test_a_signed_in_caller_still_learns_that_an_account_name_is_taken(outsider_client):
    exact = (await _check(outsider_client, "owner")).json()
    assert (exact["available"], exact["conflict_with"]) == (False, "owner")

    variant = (await _check(outsider_client, "OWNER")).json()
    assert (variant["available"], variant["conflict_with"]) == (False, "owner")
    assert "case-insensitive" in variant["message"]

    org = (await _check(outsider_client, "ACME_labs")).json()
    assert (org["available"], org["conflict_with"]) == (False, "acme-labs")

    free = (await _check(outsider_client, "no-such-account")).json()
    assert free["available"] is True


# --- cost: one lookup, not a pass over every row -------------------------------------------------------------------


async def test_an_account_name_is_looked_up_not_scanned(outsider_client, monkeypatch):
    import kohakuhub.api.validation as validation_api

    for i in range(25):
        make_user(f"crowd{i:02d}")
    calls = []
    real = validation_api.normalize_name
    monkeypatch.setattr(validation_api, "normalize_name", lambda n: calls.append(n) or real(n))

    response = await _check(outsider_client, "no-such-account")

    assert response.json()["available"] is True
    assert len(calls) <= 2, f"{len(calls)} names were normalized: the whole table was read"


async def test_a_repository_name_is_looked_up_not_scanned(owner_client, monkeypatch):
    import kohakuhub.api.validation as validation_api

    owner = User.get(User.username == "owner")
    for i in range(25):
        make_repo(owner, f"crowd-{i:02d}")
    calls = []
    real = validation_api.normalize_name
    monkeypatch.setattr(validation_api, "normalize_name", lambda n: calls.append(n) or real(n))

    response = await _check(owner_client, "fresh-name", namespace="owner", type="model")

    assert response.json()["available"] is True
    assert len(calls) <= 2, f"{len(calls)} names were normalized: every repository of the namespace was read"
