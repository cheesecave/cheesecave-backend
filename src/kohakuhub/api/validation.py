"""Name validation and conflict checking endpoints."""

import re

from fastapi import APIRouter, Depends, HTTPException
from peewee import fn
from pydantic import BaseModel

from kohakuhub.auth.dependencies import get_current_user
from kohakuhub.auth.permissions import check_namespace_permission
from kohakuhub.db import Repository, User
from kohakuhub.utils.names import RESERVED_NAMES, normalize_name, repo_name_problem  # noqa: F401 (re-exported)

router = APIRouter()

class CheckNameRequest(BaseModel):
    """Request to check if name is available."""

    name: str
    namespace: str | None = None  # For repository names
    type: str | None = None  # For repository type (model/dataset/space)


class CheckNameResponse(BaseModel):
    """Response for name availability check."""

    available: bool
    normalized_name: str
    conflict_with: str | None = None  # What the name conflicts with
    message: str


@router.post("/api/validate/check-name")
async def check_name_availability(
    req: CheckNameRequest, user: User = Depends(get_current_user)
) -> CheckNameResponse:
    """Check if a username, organization name, or repository name is available.

    This endpoint checks for:
    - Exact matches
    - Normalized conflicts (e.g., 'My-Repo' conflicts with 'my_repo')

    It needs a sign-in, and a repository name is only compared with the repositories of a namespace the caller may
    create repositories in: for any other namespace the answer is one and the same whatever exists there, so the
    check cannot be used to find out which private repositories exist or what they are called (CC-SEC-06).

    Args:
        req: Name check request
        user: The signed-in caller

    Returns:
        Availability information
    """
    name = req.name.strip()
    normalized = normalize_name(name)

    # Check if name is reserved (only for usernames/org names, not repos)
    if not (req.namespace and req.type):
        if name.lower() in RESERVED_NAMES or normalized in RESERVED_NAMES:
            return CheckNameResponse(
                available=False,
                normalized_name=normalized,
                conflict_with=name,
                message=f"Name '{name}' is reserved and cannot be used",
            )

    # Check repository name
    if req.namespace and req.type:
        if problem := repo_name_problem(name):
            return CheckNameResponse(
                available=False,
                normalized_name=normalized,
                conflict_with=None,
                message=f"Invalid repository name '{name[:100]}': {problem}",
            )
        # What exists in a namespace is only told to someone who may create there (the same rule as creating or moving
        # a repository): the answer is the same for every other namespace, existing or not, and every name in it.
        try:
            check_namespace_permission(req.namespace, user)
        except HTTPException:
            return CheckNameResponse(
                available=False,
                normalized_name=normalized,
                conflict_with=None,
                message=f"You cannot create repositories in '{req.namespace}'",
            )

        # Check if repository exists with this name
        existing = Repository.get_or_none(
            (Repository.repo_type == req.type)
            & (Repository.namespace == req.namespace)
            & (Repository.name == name)
        )

        if existing:
            return CheckNameResponse(
                available=False,
                normalized_name=normalized,
                conflict_with=f"{req.namespace}/{name}",
                message=f"Repository {req.namespace}/{name} already exists",
            )

        # Check for normalized conflicts: one query in the database, not a pass over the namespace in Python
        similar = (
            Repository.select(Repository.name)
            .where(
                (Repository.repo_type == req.type)
                & (Repository.namespace == req.namespace)
                & (fn.LOWER(fn.REPLACE(fn.REPLACE(Repository.name, "-", ""), "_", "")) == normalized)
            )
            .order_by(Repository.name)
            .first()
        )
        if similar:
            return CheckNameResponse(
                available=False,
                normalized_name=normalized,
                conflict_with=f"{req.namespace}/{similar.name}",
                message=f"Repository name conflicts with existing repository: {similar.name} (case-insensitive)",
            )

        return CheckNameResponse(
            available=True,
            normalized_name=normalized,
            message="Repository name is available",
        )

    # Check username
    existing_user = User.get_or_none(User.username == name)
    if existing_user:
        return CheckNameResponse(
            available=False,
            normalized_name=normalized,
            conflict_with=name,
            message=f"Username {name} is already taken",
        )

    # Check for normalized conflicts. Users and organizations are one table and share the stored normalized_name
    # column (indexed; registration and organization creation fill it in), so this is one lookup.
    similar = User.get_or_none(User.normalized_name == normalized)
    if similar:
        if similar.is_org:
            return CheckNameResponse(
                available=False,
                normalized_name=normalized,
                conflict_with=similar.username,
                message=f"Name conflicts with existing organization: {similar.username} (case-insensitive)",
            )
        return CheckNameResponse(
            available=False,
            normalized_name=normalized,
            conflict_with=similar.username,
            message=f"Username conflicts with existing user: {similar.username} (case-insensitive)",
        )

    return CheckNameResponse(
        available=True, normalized_name=normalized, message="Name is available"
    )
