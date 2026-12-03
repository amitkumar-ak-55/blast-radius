"""Authentication endpoints mounted under ``/api/v1/auth``."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from backend.app.deps import get_current_user
from backend.app.models.auth import LoginRequest, TokenPayload, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login")
def login(payload: LoginRequest) -> UserOut:
    """Issue token summary for credentials."""
    return UserOut(id="u-1", email=payload.email, role="admin")


@router.get("/me")
def read_me(user: TokenPayload = Depends(get_current_user)) -> UserOut:
    """Return authenticated user profile from bearer token."""
    return UserOut(id=user.sub, email=f"{user.sub}@example.com", role=user.role)


@router.post("/refresh")
def refresh_session(user: TokenPayload = Depends(get_current_user)) -> TokenPayload:
    """Renew token expiration for active user."""
    return TokenPayload(sub=user.sub, role=user.role, exp=user.exp + 3600)
