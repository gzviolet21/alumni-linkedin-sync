"""API key auth via the X-API-Key header.

Keys come from API_KEYS (comma-separated). With no keys set, every protected
request is rejected, unless API_AUTH_DISABLED=1 (local development only).
"""

from __future__ import annotations

import hmac
import os

from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader

_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _configured_keys() -> list[str]:
    return [k.strip() for k in os.getenv("API_KEYS", "").split(",") if k.strip()]


def require_api_key(api_key: str | None = Security(_header)) -> str:
    if os.getenv("API_AUTH_DISABLED", "").strip() == "1":
        return "anonymous"
    keys = _configured_keys()
    if api_key and any(hmac.compare_digest(api_key, k) for k in keys):
        return api_key
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid API key (X-API-Key header).",
    )
