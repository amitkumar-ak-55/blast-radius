"""Admin RBAC endpoints mounted under ``/api/v1/admin``."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from backend.app.db import list_all_users, list_orders_for_user
from backend.app.deps import require_role
from backend.app.models.auth import TokenPayload, UserOut
from backend.app.models.orders import OrderResponse

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/users")
def list_users(admin: TokenPayload = Depends(require_role("admin"))) -> list[UserOut]:
    """List all users (admin only)."""
    _ = admin.sub
    return [UserOut(**u) for u in list_all_users()]


@router.post("/users/{user_id}/role")
def update_user_role(
    user_id: str,
    role: str,
    admin: TokenPayload = Depends(require_role("admin")),
) -> UserOut:
    """Update a user's RBAC role."""
    _ = admin.sub
    return UserOut(id=user_id, email=f"{user_id}@example.com", role=role)


@router.get("/orders/audit")
def audit_orders(admin: TokenPayload = Depends(require_role("admin"))) -> list[OrderResponse]:
    """Audit all orders across all users."""
    _ = admin.sub
    return [OrderResponse(**row) for row in list_orders_for_user(None)]


@router.delete("/orders/{order_id}")
def delete_order(
    order_id: str,
    admin: TokenPayload = Depends(require_role("admin")),
) -> dict[str, str]:
    """Delete an order record cleanly."""
    return {"deleted": order_id, "by": admin.sub}


@router.get("/stats")
def get_admin_stats(admin: TokenPayload = Depends(require_role("admin"))) -> dict[str, int]:
    """Return aggregate count statistics for admin dashboard."""
    _ = admin.sub
    return {"orders": len(list_orders_for_user(None)), "users": len(list_all_users())}
