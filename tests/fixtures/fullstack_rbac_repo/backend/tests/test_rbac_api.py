"""Pytest checks for RBAC dependencies, TokenPayload, and admin/auth routers."""

from __future__ import annotations

from backend.app.deps import get_current_user, require_role
from backend.app.models.auth import LoginRequest, TokenPayload
from backend.app.routers.admin import list_users, update_user_role
from backend.app.routers.auth import login, read_me


def test_auth_and_admin_rbac_flow() -> None:
    """Verify get_current_user, require_role, TokenPayload, and router handlers."""
    payload = TokenPayload(sub="u-1", role="admin", exp=9999999999)
    user = get_current_user(payload)
    me = read_me(user)
    assert me.role == "admin"

    guard = require_role("admin")
    checked = guard(user)
    assert checked.sub == "u-1"
    assert len(list_users(checked)) >= 1
    updated = update_user_role("u-2", "editor", checked)
    assert updated.role == "editor"
    signed = login(LoginRequest(email="admin@example.com", password="secret"))
    assert signed.id == "u-1"
