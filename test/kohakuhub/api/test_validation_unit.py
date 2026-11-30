"""Unit tests for name validation helpers, on real user and repository rows."""

from __future__ import annotations

import pytest

import kohakuhub.api.validation as validation_api
from test.kohakuhub.support.factories import make_org, make_repo, make_user

pytestmark = pytest.mark.usefixtures("db_scope")


@pytest.mark.asyncio
async def test_check_name_availability_covers_exact_repository_conflict():
    owner = make_user("owner")
    make_repo(owner, "demo-model")

    response = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(
            name="demo-model",
            namespace="owner",
            type="model",
        ),
        user=owner,
    )

    assert response.available is False
    assert response.conflict_with == "owner/demo-model"
    assert "already exists" in response.message


@pytest.mark.asyncio
async def test_check_name_availability_covers_user_conflict_paths():
    caller = make_user("caller")
    make_user("Taken_User")

    normalized_user = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="taken-user"), user=caller
    )
    assert normalized_user.available is False
    assert normalized_user.conflict_with == "Taken_User"
    assert "case-insensitive" in normalized_user.message

    # (a second account that only differs by case or '-'/'_' cannot exist: the stored normalized name is unique)
    make_user("exact_user")

    exact_user = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="exact_user"), user=caller
    )
    assert exact_user.available is False
    assert exact_user.conflict_with == "exact_user"


@pytest.mark.asyncio
async def test_check_name_availability_covers_org_conflict_and_available_username():
    caller = make_user("caller")
    make_org("acme-team")

    org_conflict = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="acme-team"), user=caller
    )
    assert org_conflict.available is False
    assert org_conflict.conflict_with == "acme-team"

    available = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="brand-new-user"), user=caller
    )
    assert available.available is True
    assert available.message == "Name is available"


@pytest.mark.asyncio
async def test_check_name_availability_rejects_reserved_names():
    caller = make_user("caller")
    response = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="Admin"), user=caller
    )

    assert response.available is False
    assert response.conflict_with == "Admin"
    assert "reserved" in response.message


@pytest.mark.asyncio
async def test_collections_is_a_reserved_name_because_it_is_a_route():
    caller = make_user("caller")
    response = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="Collections"), user=caller
    )

    assert response.available is False and "reserved" in response.message


@pytest.mark.asyncio
async def test_check_name_availability_covers_repository_normalized_conflict_and_available():
    owner = make_user("owner")
    make_repo(owner, "My-Repo")

    normalized = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="my_repo", namespace="owner", type="model"), user=owner
    )
    assert normalized.available is False
    assert normalized.conflict_with == "owner/My-Repo"
    assert "case-insensitive" in normalized.message

    available = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="other-repo", namespace="owner", type="model"), user=owner
    )
    assert available.available is True
    assert available.message == "Repository name is available"


@pytest.mark.asyncio
async def test_check_name_availability_covers_organization_conflict_on_stored_normalized_name():
    caller = make_user("caller")
    # The organization lookup trusts the stored normalized_name column. The name
    # normalizes to "acmeteam" and no username normalizes to it, so only this row conflicts.
    make_org("acme", normalized_name="acmeteam")

    response = await validation_api.check_name_availability(
        validation_api.CheckNameRequest(name="acme-team"), user=caller
    )

    assert response.available is False
    assert response.normalized_name == "acmeteam"
    assert response.conflict_with == "acme"
    assert "organization" in response.message
