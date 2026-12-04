"""Order Pydantic schemas referencing user schemas."""

from __future__ import annotations

from pydantic import BaseModel

from backend.app.models.auth import UserOut


class OrderCreate(BaseModel):
    """Payload to create a new order."""

    item_sku: str
    quantity: int


class OrderResponse(BaseModel):
    """Serialized order response with optional expanded buyer metadata."""

    id: str
    owner_id: str
    total_cents: int
    status: str
    owner: UserOut | None = None
