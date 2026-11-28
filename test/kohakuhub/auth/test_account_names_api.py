"""An account name is one plain path segment: a name with a slash or dot segments is refused at every place an account
is created (CC-SEC-04). Refused names create nothing."""

from kohakuhub.db import User


HOSTILE = "alice/../owner"


async def test_registration_refuses_a_name_with_a_slash_or_dot_segments(client):
    response = await client.post(
        "/api/auth/register",
        json={"username": HOSTILE, "email": "hostile-reg@example.com", "password": "KohakuTest123!"},
    )

    assert response.status_code == 400
    assert User.get_or_none(User.email == "hostile-reg@example.com") is None


async def test_organization_creation_refuses_such_a_name(owner_client):
    response = await owner_client.post(
        "/org/create",
        json={"name": HOSTILE, "description": "x"},
    )

    assert response.status_code == 400
    assert User.get_or_none(User.username == HOSTILE) is None


async def test_admin_user_creation_refuses_such_a_name(admin_client):
    response = await admin_client.post(
        "/admin/api/users",
        json={"username": HOSTILE, "email": "hostile-admin@example.com", "password": "KohakuTest123!"},
    )

    assert response.status_code == 400
    assert User.get_or_none(User.email == "hostile-admin@example.com") is None
