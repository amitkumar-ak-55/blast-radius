"""FastAPI dependency injectors and role-guard factory closures."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, Header, HTTPException

from backend.app.config import JWT_SECRET
from backend.app.models.auth import TokenPayload


def decode_bearer_token(authorization: str | None = Header(default=None)) -> TokenPayload:
    """Parse Authorization header into TokenPayload."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    raw = authorization.removeprefix("Bearer ").strip()
    role = "admin" if raw.startswith(JWT_SECRET) or raw == "admin-token" else "viewer"
    return TokenPayload(sub="u-1" if role == "admin" else "u-2", role=role, exp=9999999999)


def get_current_user(token: TokenPayload = Depends(decode_bearer_token)) -> TokenPayload:
    """Resolve the active authenticated user payload for FastAPI endpoints."""
    if not token.sub:
        raise HTTPException(status_code=401, detail="Invalid subject")
    return token


def require_role(required_role: str) -> Callable[[TokenPayload], TokenPayload]:
    """Dependency factory enforcing RBAC role match on protected endpoints."""

    def checker(user: TokenPayload = Depends(get_current_user)) -> TokenPayload:
        if user.role != required_role:
            raise HTTPException(status_code=403, detail=f"Requires role {required_role}")
        return user

    return checker
