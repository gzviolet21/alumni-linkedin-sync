"""Environment helpers."""

from __future__ import annotations

import os


def env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def env_float(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    return float(value) if value else default


def env_str(name: str, default: str) -> str:
    value = os.getenv(name, "").strip()
    return value if value else default
