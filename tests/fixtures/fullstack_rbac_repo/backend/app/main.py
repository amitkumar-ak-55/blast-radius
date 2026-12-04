"""FastAPI application wiring nested ``/api/v1`` routers."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

from backend.app.routers import admin, auth, orders

app = FastAPI(title="Fullstack RBAC Demo")

api_v1 = APIRouter(prefix="/api/v1")
api_v1.include_router(auth.router)
api_v1.include_router(orders.router)
api_v1.include_router(admin.router)
app.include_router(api_v1)
