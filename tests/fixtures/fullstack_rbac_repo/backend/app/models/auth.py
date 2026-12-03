"""Authentication and user Pydantic models."""

from __future__ import annotations

from pydantic import BaseModel


class TokenPayload(BaseModel):
    """Decoded authentication token claims shared across dependencies and routes."""

    sub: str
    role: str
    exp: int


class UserOut(BaseModel):
    """Public user representation returned to frontend clients."""

    id: str
    email: str
    role: str


class LoginRequest(BaseModel):
    """Credentials submitted to ``POST /api/v1/auth/login``."""

    email: str
    password: str
