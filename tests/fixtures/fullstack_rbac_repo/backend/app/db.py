"""In-memory data store helpers for RBAC and orders."""

from __future__ import annotations

from typing import Any

_USERS: dict[str, dict[str, Any]] = {
    "u-1": {"email": "admin@example.com", "role": "admin", "id": "u-1"},
    "u-2": {"email": "viewer@example.com", "role": "viewer", "id": "u-2"},
}

_ORDERS: list[dict[str, Any]] = [
    {"id": "ord-1", "owner_id": "u-2", "total_cents": 4200, "status": "paid"},
]


def find_user_by_id(user_id: str) -> dict[str, Any] | None:
    """Return user record if present."""
    return _USERS.get(user_id)


def list_all_users() -> list[dict[str, Any]]:
    """Return sorted list of user records."""
    return [_USERS[k] for k in sorted(_USERS)]


def list_orders_for_user(user_id: str | None = None) -> list[dict[str, Any]]:
    """Return orders optionally filtered by owner ID."""
    if user_id is None:
        return list(_ORDERS)
    return [row for row in _ORDERS if row["owner_id"] == user_id]
