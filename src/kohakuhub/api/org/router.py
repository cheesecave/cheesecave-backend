"""Organization related API endpoints."""

from fastapi import APIRouter, Depends, HTTPException, Request
from peewee import fn
from pydantic import BaseModel

from kohakuhub.db import Repository, User, UserOrganization, db
from kohakuhub.constants import ERROR_USER_NOT_FOUND, ORG_ROLE_SUPER_ADMIN, ORG_ROLES
from kohakuhub.db_operations import (
    create_organization,
    create_user_organization,
    delete_user_organization,
    get_organization,
    get_user_by_username,
    get_user_organization,
    list_organization_members,
    list_user_organizations,
    update_user_organization,
)
from kohakuhub.logger import get_logger
from kohakuhub.api.fallback import with_user_fallback
from kohakuhub.auth.dependencies import get_current_user, get_optional_user
from kohakuhub.auth.permissions import filter_readable_repositories
from kohakuhub.utils.names import RESERVED_NAMES, account_name_problem, normalize_name

# Error messages
_ERR_ORG_NOT_FOUND = "Organization not found"

logger = get_logger("ORG")

router = APIRouter()


def _check_role_change(
    org: User,
    actor: UserOrganization,
    target: UserOrganization | None,
    new_role: str | None,
) -> None:
    """Reject role changes the actor may not make.

    ``new_role`` is the requested role, or None when the membership is removed
    (``target`` is None when a new member is being added). Only a super-admin may
    grant, change or remove the super-admin role, and the last super-admin stays.
    """
    if new_role is not None and new_role not in ORG_ROLES:
        raise HTTPException(
            400, detail=f"Invalid role. Must be one of: {', '.join(ORG_ROLES)}"
        )
    touches_super = ORG_ROLE_SUPER_ADMIN in (new_role, target and target.role)
    if touches_super and actor.role != ORG_ROLE_SUPER_ADMIN:
        raise HTTPException(403, detail="Only a super-admin can manage super-admins")
    if target and target.role == ORG_ROLE_SUPER_ADMIN and new_role != ORG_ROLE_SUPER_ADMIN:
        remaining = [
            m
            for m in list_organization_members(org)
            if m.role == ORG_ROLE_SUPER_ADMIN and m.id != target.id
        ]
        if not remaining:
            raise HTTPException(
                409, detail="Cannot demote or remove the last super-admin"
            )


class CreateOrganizationPayload(BaseModel):
    name: str
    description: str | None = None


@router.post("/create")
async def create_organization_endpoint(
    payload: CreateOrganizationPayload, user: User = Depends(get_current_user)
):
    """Create a new organization with default quotas."""

    if problem := account_name_problem(payload.name):
        raise HTTPException(
            400, detail=f"Organization name '{payload.name}' is not allowed: {problem}"
        )

    # Check if organization name is reserved
    if (
        payload.name.lower() in RESERVED_NAMES
        or normalize_name(payload.name) in RESERVED_NAMES
    ):
        logger.warning(
            f"Organization creation failed: name '{payload.name}' is reserved"
        )
        raise HTTPException(
            400,
            detail=f"Organization name '{payload.name}' is reserved and cannot be used",
        )

    # Check if organization already exists and create atomically
    with db.atomic():
        existing_org = get_organization(payload.name)
        if existing_org:
            raise HTTPException(400, detail="Organization name already exists")

        # Create organization with default quotas
        org = create_organization(payload.name, payload.description)

        # Add creator as super-admin (using ForeignKey objects)
        create_user_organization(user, org, "super-admin")

    logger.info(f"User {user.username} created organization: {org.username}")

    return {"success": True, "name": org.username}


def _count_repos_by_type(namespace: str, viewer: User | None = None) -> dict[str, int]:
    """Return repo counts in ``namespace`` grouped by type, of the repositories ``viewer`` may read.

    Single ``GROUP BY repo_type`` SQL — replaces the frontend pattern of
    listing 1000 rows × 3 types per org card just to read ``.length``.
    See issue #63. Private repositories count only for who may read them: an
    anonymous count of all of them told that a private repository exists (CC-SEC-06).
    """
    counts: dict[str, int] = {"model": 0, "dataset": 0, "space": 0}
    for row in (
        filter_readable_repositories(
            Repository.select(Repository.repo_type, fn.COUNT(Repository.id).alias("c")),
            viewer,
            namespace,
        )
        .group_by(Repository.repo_type)
        .dicts()
    ):
        counts[row["repo_type"]] = row["c"]
    counts["total"] = counts["model"] + counts["dataset"] + counts["space"]
    return counts


@router.get("/{org_name}")
@with_user_fallback("profile")
async def get_organization_info(
    org_name: str,
    request: Request,
    fallback: bool = True,
    user: User | None = Depends(get_optional_user),
):
    """Get organization details.

    Includes a ``repo_count`` field grouped by repo type so the orgs grid
    page can render the per-card "X repos" badge without fan-out listing
    (see issue #63). The count covers the repos of the namespace the caller
    may read: a member sees public + private, everybody else the public ones.

    Query params:
        fallback: Set to "false" to disable fallback to external sources (default: true)
    """
    org = get_organization(org_name)
    if not org:
        raise HTTPException(404, detail=_ERR_ORG_NOT_FOUND)
    return {
        "name": org.username,
        "description": org.description,
        "created_at": org.created_at,
        "repo_count": _count_repos_by_type(org_name, user),
        "_source": "local",  # Tag local orgs
    }


class AddMemberPayload(BaseModel):
    username: str
    role: str


@router.post("/{org_name}/members")
async def add_member(
    org_name: str,
    payload: AddMemberPayload,
    current_user: User = Depends(get_current_user),
):
    """Add a member to an organization."""
    org = get_organization(org_name)
    if not org:
        raise HTTPException(404, detail=_ERR_ORG_NOT_FOUND)

    # Check if the current user is an admin of the organization
    user_org = get_user_organization(current_user, org)
    if not user_org or user_org.role not in ["admin", "super-admin"]:
        raise HTTPException(403, detail="Not authorized to add members")

    # Get the user to add
    user_to_add = get_user_by_username(payload.username)
    if not user_to_add:
        raise HTTPException(404, detail=ERROR_USER_NOT_FOUND)

    # Check if already a member
    existing = get_user_organization(user_to_add, org)
    if existing:
        raise HTTPException(400, detail="User is already a member of the organization")

    _check_role_change(org, user_org, None, payload.role)

    # Add member using ForeignKey objects
    create_user_organization(user_to_add, org, payload.role)
    return {"success": True, "message": "Member added successfully"}


@router.delete("/{org_name}/members/{username}")
async def remove_member_endpoint(
    org_name: str,
    username: str,
    current_user: User = Depends(get_current_user),
):
    """Remove a member from an organization."""
    org = get_organization(org_name)
    if not org:
        raise HTTPException(404, detail=_ERR_ORG_NOT_FOUND)

    # Check if the current user is an admin of the organization
    user_org = get_user_organization(current_user, org)
    if not user_org or user_org.role not in ["admin", "super-admin"]:
        raise HTTPException(403, detail="Not authorized to remove members")

    # Get the user to remove
    user_to_remove = get_user_by_username(username)
    if not user_to_remove:
        raise HTTPException(404, detail=ERROR_USER_NOT_FOUND)

    # Get the membership
    membership = get_user_organization(user_to_remove, org)
    if not membership:
        raise HTTPException(404, detail="User is not a member of the organization")

    _check_role_change(org, user_org, membership, None)

    # Remove member using object operation
    delete_user_organization(membership)
    return {"success": True, "message": "Member removed successfully"}


@router.get("/users/{username}/orgs")
async def list_user_organizations_endpoint(username: str):
    """List organizations a user belongs to."""
    user = get_user_by_username(username)
    if not user:
        raise HTTPException(404, detail=ERROR_USER_NOT_FOUND)

    # Use backref to get user's org memberships
    orgs = list_user_organizations(user)
    return {
        "organizations": [
            {
                "name": org.organization.username,
                "description": org.organization.description,
                "role": org.role,
            }
            for org in orgs
        ]
    }


class UpdateMemberRolePayload(BaseModel):
    role: str


@router.put("/{org_name}/members/{username}")
async def update_member_role_endpoint(
    org_name: str,
    username: str,
    payload: UpdateMemberRolePayload,
    current_user: User = Depends(get_current_user),
):
    """Update a member's role in an organization."""
    org = get_organization(org_name)
    if not org:
        raise HTTPException(404, detail=_ERR_ORG_NOT_FOUND)

    # Check if the current user is an admin of the organization
    user_org = get_user_organization(current_user, org)
    if not user_org or user_org.role not in ["admin", "super-admin"]:
        raise HTTPException(403, detail="Not authorized to update member roles")

    # Get the user to update
    user_to_update = get_user_by_username(username)
    if not user_to_update:
        raise HTTPException(404, detail=ERROR_USER_NOT_FOUND)

    # Get the membership
    membership = get_user_organization(user_to_update, org)
    if not membership:
        raise HTTPException(404, detail="User is not a member of the organization")

    _check_role_change(org, user_org, membership, payload.role)

    # Update role using object operation
    update_user_organization(membership, role=payload.role)
    return {"success": True, "message": "Member role updated successfully"}


@router.get("/{org_name}/members")
async def list_organization_members_endpoint(org_name: str):
    """List organization members."""
    org = get_organization(org_name)
    if not org:
        raise HTTPException(404, detail=_ERR_ORG_NOT_FOUND)

    # Get all members using backref
    members = list_organization_members(org)

    return {
        "members": [
            {
                "user": m.user.username,
                "role": m.role,
            }
            for m in members
        ]
    }
