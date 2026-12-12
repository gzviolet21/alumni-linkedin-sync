"""Local CSV I/O: applies A1 range updates in memory."""

from __future__ import annotations

import csv
import os
import re
from typing import Any

from .layout import AUTO_REVIEW_HEADERS, COL_CANDIDATES, COL_NOTES, HEADER_ROW


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


class CsvBatchWriter:
    """Applies A1 range updates in memory to a CSV table and saves to output_path on flush()."""

    def __init__(self, rows: list[list[str]], output_path: str, *, dry_run: bool = False) -> None:
        self.rows = [list(r) for r in rows]
        self.output_path = output_path
        self.dry_run = dry_run
        self.total_flushes = 0
        self.total_ranges_written = 0

        # Ensure header row (row 3) has U:Z labels if extending a 20-column export.
        if len(self.rows) >= HEADER_ROW:
            header = self.rows[HEADER_ROW - 1]
            if len(header) < COL_NOTES:
                header.extend([""] * (COL_NOTES - len(header)))
            for offset, label in enumerate(AUTO_REVIEW_HEADERS):
                col_idx = COL_CANDIDATES - 1 + offset
                if not header[col_idx].strip():
                    header[col_idx] = label

    def queue(self, row_number: int, range_name: str, values: list[list[Any]]) -> None:
        if self.dry_run:
            print(f"DRY RUN update {range_name}: {values}")
            return
        match = re.match(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$", range_name.upper())
        if not match:
            raise ValueError(f"Unsupported A1 range: {range_name}")
        start_col = _col_letters_to_index(match.group(1))
        start_row = int(match.group(2))
        for r_offset, row_vals in enumerate(values):
            target_row_idx = start_row - 1 + r_offset
            while len(self.rows) <= target_row_idx:
                self.rows.append([])
            target_row = self.rows[target_row_idx]
            needed_len = start_col - 1 + len(row_vals)
            if len(target_row) < needed_len:
                target_row.extend([""] * (needed_len - len(target_row)))
            for c_offset, val in enumerate(row_vals):
                target_row[start_col - 1 + c_offset] = "" if val is None else str(val)
        self.total_ranges_written += 1

    def maybe_flush(self) -> None:
        pass

    def flush(self) -> None:
        if self.dry_run:
            return
        parent = os.path.dirname(self.output_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.output_path, "w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerows(self.rows)
        self.total_flushes += 1


def load_csv_rows(csv_path: str) -> list[list[str]]:
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle))
