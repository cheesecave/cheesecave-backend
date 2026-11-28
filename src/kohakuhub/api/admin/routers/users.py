"""User management endpoints for admin API."""

from typing import Literal

import bcrypt
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from kohakuhub.db import Repository, User, db
from kohakuhub.db_operations import create_user, delete_user
from kohakuhub.logger import get_logger
from kohakuhub.utils.names import account_name_problem
from kohakuhub.usage import namespace_usage
from kohakuhub.api.admin.utils import verify_admin_token
from kohakuhub.config import cfg
from kohakuhub.password_policy import Password
from kohakuhub.password_reset import (
    DEFAULT_TTL,
    TTL_CHOICES,
    TTL_KEYS,
    active_link,
    iso,
    issue_link,
    revoke_links,
)

logger = get_logger("ADMIN")
router = APIRouter()


# ===== Models =====


class UserInfo(BaseModel):
    """User information response."""

    id: int
    username: str
    email: str | None  # Nullable for organizations
    email_verified: bool
    is_active: bool
    is_org: bool  # Add org flag
    private_quota_bytes: int | None
    public_quota_bytes: int | None
    private_used_bytes: int
    public_used_bytes: int
    created_at: str


class CreateUserRequest(BaseModel):
    """Request to create a new user."""

    username: str
    email: str
    password: Password
    email_verified: bool = False
    is_active: bool = True
    private_quota_bytes: int | None = None
    public_quota_bytes: int | None = None


class PasswordResetLinkRequest(BaseModel):
    """Which of the fixed lifetimes the link gets (15 minutes to 7 days); nothing else is accepted."""

    ttl: Literal[TTL_KEYS] = DEFAULT_TTL


# ===== Endpoints =====


@router.get("/users/{username}")
async def get_user_info(
    username: str,
    _admin: bool = Depends(verify_admin_token),
):
    """Get detailed user or organization information.

    Args:
        username: Username or org name to query
        _admin: Admin authentication (dependency)

    Returns:
        User/org information

    Raises:
        HTTPException: If user/org not found
    """

    user = User.get_or_none(User.username == username)

    if not user:
        raise HTTPException(404, detail={"error": f"User/org not found: {username}"})

    used = namespace_usage([user.username])[user.username]
    return UserInfo(
        id=user.id,
        username=user.username,
        email=user.email,
        email_verified=user.email_verified,
        is_active=user.is_active,
        is_org=user.is_org,  # Add org flag
        private_quota_bytes=user.private_quota_bytes,
        public_quota_bytes=user.public_quota_bytes,
        private_used_bytes=used["private"],
        public_used_bytes=used["public"],
        created_at=user.created_at.isoformat(),
    )


@router.get("/users")
async def list_users(
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
    include_orgs: bool = False,
    _admin: bool = Depends(verify_admin_token),
):
    """List all users with quota information.

    Args:
        search: Search by username or email (optional)
        limit: Maximum number of users to return
        offset: Offset for pagination
        include_orgs: Include organizations in results (default: False)
        _admin: Admin authentication (dependency)

    Returns:
        List of users with quota information
    """

    # Filter by type
    if include_orgs:
        users_query = User.select()  # Include both users and orgs
    else:
        users_query = User.select().where(User.is_org == False)  # Users only

    # Add search filter if provided
    if search:
        users_query = users_query.where(
            (User.username.contains(search)) | (User.email.contains(search))
        )

    total = users_query.count()
    users_query = users_query.order_by(User.id).limit(limit).offset(offset)

    users_page = list(users_query)
    used = namespace_usage(u.username for u in users_page)
    users = [
        {
            "id": u.id,
            "username": u.username,
            "email": u.email,
            "email_verified": u.email_verified,
            "is_active": u.is_active,
            "is_org": u.is_org,  # Add org flag
            "private_quota_bytes": u.private_quota_bytes,
            "public_quota_bytes": u.public_quota_bytes,
            "private_used_bytes": used[u.username]["private"],
            "public_used_bytes": used[u.username]["public"],
            "created_at": u.created_at.isoformat(),
        }
        for u in users_page
    ]

    return {
        "users": users,
        "total": total,
        "limit": limit,
        "offset": offset,
        "search": search,
    }


@router.post("/users")
async def create_user_admin(
    request: CreateUserRequest,
    _admin: bool = Depends(verify_admin_token),
):
    """Create a new user (admin only).

    Args:
        request: User creation request
        _admin: Admin authentication (dependency)

    Returns:
        Created user information

    Raises:
        HTTPException: If username or email already exists
    """

    # Hash password
    password_hash = bcrypt.hashpw(request.password.encode(), bcrypt.gensalt()).decode()

    # Check if user already exists and create atomically
    if problem := account_name_problem(request.username):
        raise HTTPException(
            400, detail={"error": f"Username '{request.username}' is not allowed: {problem}"}
        )

    with db.atomic():
        existing_username = User.get_or_none(User.username == request.username)
        if existing_username:
            raise HTTPException(
                400, detail={"error": f"Username already exists: {request.username}"}
            )

        existing_email = User.get_or_none(User.email == request.email)
        if existing_email:
            raise HTTPException(
                400, detail={"error": f"Email already exists: {request.email}"}
            )

        # Create user with quotas (defaults applied if not specified)
        user = create_user(
            username=request.username,
            email=request.email,
            password_hash=password_hash,
            email_verified=request.email_verified,
            is_active=request.is_active,
            private_quota_bytes=request.private_quota_bytes,
            public_quota_bytes=request.public_quota_bytes,
        )

    logger.info(f"Admin created user: {user.username}")

    used = namespace_usage([user.username])[user.username]
    return UserInfo(
        id=user.id,
        username=user.username,
        email=user.email,
        email_verified=user.email_verified,
        is_active=user.is_active,
        is_org=user.is_org,
        private_quota_bytes=user.private_quota_bytes,
        public_quota_bytes=user.public_quota_bytes,
        private_used_bytes=used["private"],
        public_used_bytes=used["public"],
        created_at=user.created_at.isoformat(),
    )


@router.delete("/users/{username}")
async def delete_user_admin(
    username: str,
    force: bool = False,
    _admin: bool = Depends(verify_admin_token),
):
    """Delete a user (admin only).

    WARNING: This will delete all user's sessions, tokens, and org memberships.
    Repositories owned by the user will be transferred to a default admin user
    or deleted if force=true.

    Args:
        username: Username to delete
        force: If true, delete user even if they own repositories (repositories will be deleted)
        _admin: Admin authentication (dependency)

    Returns:
        Success message with deletion info

    Raises:
        HTTPException: If user not found or has repositories (without force)
    """

    user = User.get_or_none(User.username == username)

    if not user:
        raise HTTPException(404, detail={"error": f"User not found: {username}"})

    # Get all repositories owned by this user (using FK)
    owned_repos = list(Repository.select().where(Repository.owner == user))

    # Check if user owns repositories
    if owned_repos and not force:
        raise HTTPException(
            400,
            detail={
                "error": "User owns repositories",
                "message": f"User owns {len(owned_repos)} repository(ies). Use force=true to delete user and their repositories.",
                "owned_repositories": [
                    f"{r.repo_type}:{r.full_id}" for r in owned_repos
                ],
            },
        )

    # One transaction deletes the user, cascades their repositories away and
    # schedules each repository's storage cleanup (LakeFS, S3, LFS objects).
    deleted_repos = [f"{repo.repo_type}:{repo.full_id}" for repo in owned_repos]
    delete_user(user)

    logger.warning(
        f"Admin deleted user: {username} (deleted {len(deleted_repos)} repositories; "
        "storage cleanup scheduled)"
    )

    return {
        "message": f"User deleted: {username}",
        "deleted_repositories": deleted_repos,
        "storage_cleanup": "scheduled" if deleted_repos else "none",
    }


@router.patch("/users/{username}/email-verification")
async def set_email_verification(
    username: str,
    verified: bool,
    _admin: bool = Depends(verify_admin_token),
):
    """Set email verification status for a user.

    Args:
        username: Username to update
        verified: Email verification status
        _admin: Admin authentication (dependency)

    Returns:
        Updated user information

    Raises:
        HTTPException: If user not found
    """

    user = User.get_or_none(User.username == username)
    if not user:
        raise HTTPException(404, detail={"error": f"User not found: {username}"})

    user.email_verified = verified
    user.save()

    logger.info(f"Admin set email_verified={verified} for user: {username}")

    return {
        "username": user.username,
        "email": user.email,
        "email_verified": user.email_verified,
    }


class UpdateQuotaRequest(BaseModel):
    """Request to update user/org quota."""

    private_quota_bytes: int | None = None
    public_quota_bytes: int | None = None


@router.put("/users/{username}/quota")
async def update_user_quota(
    username: str,
    request: UpdateQuotaRequest,
    _admin: bool = Depends(verify_admin_token),
):
    """Update storage quota for user or organization.

    Args:
        username: Username or org name
        request: Quota update request
        _admin: Admin authentication

    Returns:
        Updated quota information

    Raises:
        HTTPException: If user/org not found
    """
    user = User.get_or_none(User.username == username)
    if not user:
        raise HTTPException(404, detail={"error": f"User/org not found: {username}"})

    # Update quotas
    user.private_quota_bytes = request.private_quota_bytes
    user.public_quota_bytes = request.public_quota_bytes
    user.save(only=[User.private_quota_bytes, User.public_quota_bytes])
    used = namespace_usage([user.username])[user.username]

    logger.info(
        f"Admin updated quota for {username}: "
        f"private={request.private_quota_bytes}, public={request.public_quota_bytes}"
    )

    return {
        "username": user.username,
        "private_quota_bytes": user.private_quota_bytes,
        "public_quota_bytes": user.public_quota_bytes,
        "private_used_bytes": used["private"],
        "public_used_bytes": used["public"],
    }


# ===== Password reset links =====


def _get_user_for_link(username: str) -> User:
    user = User.get_or_none(User.username == username)
    if user is None:
        raise HTTPException(404, detail={"error": f"User not found: {username}"})
    return user


@router.post("/users/{username}/password-reset-link")
async def create_password_reset_link(
    username: str,
    request: PasswordResetLinkRequest | None = None,
    _admin: bool = Depends(verify_admin_token),
):
    """Make a one-time link with which the account's owner sets a new password (admin only).

    The link is returned once and cannot be read again; a new link replaces the unused one. The token sits in the URL
    fragment, so it reaches neither a server log nor a Referer header. Nothing is sent: the administrator hands it over.
    """

    user = _get_user_for_link(username)
    if user.is_org:
        raise HTTPException(400, detail={"error": "Organizations have no password"})
    if not user.is_active:
        raise HTTPException(400, detail={"error": "Account is disabled"})

    ttl = request.ttl if request else DEFAULT_TTL
    raw, row = issue_link(user, ttl)
    # who, for how long: never the token
    logger.info(f"Admin made a password reset link for {user.username} (valid {ttl})")

    return {
        "username": user.username,
        "url": f"{cfg.app.base_url.rstrip('/')}/reset-password#token={raw}",
        "ttl": ttl,
        "created_at": iso(row.created_at),
        "expires_at": iso(row.expires_at),
    }


@router.get("/users/{username}/password-reset-link")
async def get_password_reset_link_status(
    username: str,
    _admin: bool = Depends(verify_admin_token),
):
    """Whether a link is waiting for the account, until when, and the lifetimes that can be chosen (admin only)."""

    row = active_link(_get_user_for_link(username))
    return {
        "active": row is not None,
        "created_at": iso(row.created_at) if row else None,
        "expires_at": iso(row.expires_at) if row else None,
        "default": DEFAULT_TTL,
        "choices": [{"key": key, "seconds": seconds, "label": label} for key, seconds, label in TTL_CHOICES],
    }


@router.delete("/users/{username}/password-reset-link")
async def revoke_password_reset_link(
    username: str,
    _admin: bool = Depends(verify_admin_token),
):
    """Withdraw the link that is waiting for the account (admin only)."""

    user = _get_user_for_link(username)
    revoked = revoke_links(user)
    logger.info(f"Admin withdrew the password reset link of {user.username} ({revoked})")
    return {"revoked": revoked}
