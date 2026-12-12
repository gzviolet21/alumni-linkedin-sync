"""Google Sheets I/O: retrying batched writer."""

from __future__ import annotations

import os
import random
import time
from typing import Any, Callable, TypeVar

import gspread
import requests
from gspread.exceptions import APIError as GSpreadAPIError

from ..config import env_float, env_int
from ..core.constants import RETRYABLE_HTTP_STATUSES

T = TypeVar("T")


def _gspread_status_code(exc: GSpreadAPIError) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


def with_sheets_retry(
    operation: Callable[[], T],
    *,
    description: str = "Google Sheets request",
    max_retries: int | None = None,
    initial_backoff: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    retries = env_int("SHEETS_MAX_RETRIES", 5) if max_retries is None else max_retries
    base_delay = (
        env_float("SHEETS_INITIAL_BACKOFF_SECONDS", 2.0)
        if initial_backoff is None
        else initial_backoff
    )

    attempt = 0
    while True:
        try:
            return operation()
        except GSpreadAPIError as exc:
            status = _gspread_status_code(exc)
            if status not in RETRYABLE_HTTP_STATUSES or attempt >= retries:
                raise
            wait = min(base_delay * (2**attempt), 60.0) + random.uniform(0.1, 0.8)
            print(
                f"[Sheets retry {attempt + 1}/{retries}] {description} hit HTTP {status}; "
                f"backing off {wait:.1f}s..."
            )
            sleep_fn(wait)
            attempt += 1
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            if attempt >= retries:
                raise
            wait = min(base_delay * (2**attempt), 60.0) + random.uniform(0.1, 0.8)
            print(
                f"[Sheets retry {attempt + 1}/{retries}] {description} network error ({exc}); "
                f"backing off {wait:.1f}s..."
            )
            sleep_fn(wait)
            attempt += 1


class SheetBatchWriter:
    """Buffers A1 range updates and commits them via a single Sheets batchUpdate call."""

    def __init__(
        self,
        ws: Any,
        *,
        dry_run: bool = False,
        batch_rows: int = 10,
        max_retries: int | None = None,
        initial_backoff: float | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ws = ws
        self.dry_run = dry_run
        self.batch_rows = max(1, batch_rows)
        self.max_retries = max_retries
        self.initial_backoff = initial_backoff
        self.sleep_fn = sleep_fn
        self._pending: list[dict[str, Any]] = []
        self._queued_rows: set[int] = set()
        self.total_flushes = 0
        self.total_ranges_written = 0

    def queue(self, row_number: int, range_name: str, values: list[list[Any]]) -> None:
        if self.dry_run:
            print(f"DRY RUN update {range_name}: {values}")
            return
        self._pending.append({"range": range_name, "values": values})
        self._queued_rows.add(row_number)

    def maybe_flush(self) -> None:
        if not self.dry_run and len(self._queued_rows) >= self.batch_rows:
            self.flush()

    def flush(self) -> None:
        if self.dry_run or not self._pending:
            return
        payload = list(self._pending)
        row_count = len(self._queued_rows)
        with_sheets_retry(
            lambda: self.ws.batch_update(payload, value_input_option="RAW"),
            description=f"batch_update ({len(payload)} ranges across {row_count} rows)",
            max_retries=self.max_retries,
            initial_backoff=self.initial_backoff,
            sleep_fn=self.sleep_fn,
        )
        self.total_flushes += 1
        self.total_ranges_written += len(payload)
        self._pending.clear()
        self._queued_rows.clear()


def connect_sheet() -> Any:
    service_account_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
    spreadsheet_id = os.getenv("SPREADSHEET_ID", "")
    sheet_name = os.getenv("SHEET_NAME", "DATABASE")
    if not spreadsheet_id:
        raise RuntimeError("SPREADSHEET_ID is required.")

    def _open() -> Any:
        gc = gspread.service_account(filename=service_account_file)
        return gc.open_by_key(spreadsheet_id).worksheet(sheet_name)

    return with_sheets_retry(_open, description=f"open worksheet '{sheet_name}'")
