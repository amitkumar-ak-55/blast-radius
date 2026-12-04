"""Pytest checks for order endpoints and OrderResponse model."""

from __future__ import annotations

from backend.app.deps import get_current_user
from backend.app.models.auth import TokenPayload
from backend.app.models.orders import OrderCreate, OrderResponse
from backend.app.routers.orders import cancel_order, create_order, list_orders


def test_orders_crud() -> None:
    """Verify orders router endpoints construct OrderResponse objects."""
    user = get_current_user(TokenPayload(sub="u-2", role="viewer", exp=9999999999))
    existing = list_orders(user)
    assert isinstance(existing[0], OrderResponse)

    created = create_order(OrderCreate(item_sku="sku-1", quantity=2), user)
    assert created.total_cents == 2000
    cancelled = cancel_order(created.id, user)
    assert cancelled.status == "cancelled"
