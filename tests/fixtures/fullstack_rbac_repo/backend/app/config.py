"""Runtime configuration settings."""

from __future__ import annotations

import os

JWT_SECRET = os.getenv("JWT_SECRET", "dev-only-secret")
API_PREFIX = "/api/v1"
DEFAULT_PAGE_SIZE = 25
