"""Orders endpoints mounted under ``/api/v1/orders``."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from backend.app.db import list_orders_for_user
from backend.app.deps import get_current_user
from backend.app.models.auth import TokenPayload
from backend.app.models.orders import OrderCreate, OrderResponse

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get("")
def list_orders(user: TokenPayload = Depends(get_current_user)) -> list[OrderResponse]:
    """List orders belonging to the authenticated user."""
    rows = list_orders_for_user(user.sub)
    return [OrderResponse(**row) for row in rows]


@router.post("")
def create_order(
    payload: OrderCreate,
    user: TokenPayload = Depends(get_current_user),
) -> OrderResponse:
    """Create a new order owned by current user."""
    return OrderResponse(
        id="ord-new",
        owner_id=user.sub,
        total_cents=payload.quantity * 1000,
        status="pending",
    )


@router.get("/{order_id}")
def get_order(
    order_id: str,
    user: TokenPayload = Depends(get_current_user),
) -> OrderResponse:
    """Fetch a single order by identifier."""
    return OrderResponse(id=order_id, owner_id=user.sub, total_cents=4200, status="paid")


@router.post("/{order_id}/cancel")
def cancel_order(
    order_id: str,
    user: TokenPayload = Depends(get_current_user),
) -> OrderResponse:
    """Cancel an existing order for current user."""
    return OrderResponse(id=order_id, owner_id=user.sub, total_cents=4200, status="cancelled")
