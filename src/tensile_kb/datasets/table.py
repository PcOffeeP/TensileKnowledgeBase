"""Read a single immutable table snapshot; retain the source cells for provenance."""

import csv
import io
import math
from contextlib import closing


def _read_xlsx_cells(data: bytes, sheet_name: str | None, header_row: int) -> list[tuple]:
    import openpyxl

    with closing(
        openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ) as val_book:
        val_sheet = val_book[sheet_name] if sheet_name else val_book.active
        val_sheet.reset_dimensions()
        cells = list(val_sheet.values)

    # Detect uncached formula cells (standard '=...' and ArrayFormula where data_type == 'f'
    # but data_only=True yields None) so formula rows are never silently dropped or misread.
    with closing(
        openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    ) as raw_book:
        raw_sheet = raw_book[sheet_name] if sheet_name else raw_book.active
        raw_sheet.reset_dimensions()
        raw_rows = list(raw_sheet.iter_rows(values_only=False))

    for idx in range(header_row, max(len(cells), len(raw_rows))):
        val_row = cells[idx] if idx < len(cells) else ()
        raw_row = raw_rows[idx] if idx < len(raw_rows) else ()
        for col_idx, cell in enumerate(raw_row):
            if getattr(cell, "data_type", None) == "f":
                cached = val_row[col_idx] if col_idx < len(val_row) else None
                if cached is None:
                    raise ValueError(
                        f"XLSX row {idx + 1} col {col_idx + 1} contains an uncached formula"
                    )
    return cells


def read_rows(data, cfg, required):
    if cfg.file_format == "csv":
        cells = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True))
    else:
        cells = _read_xlsx_cells(data, cfg.sheet_name, cfg.header_row)
    if len(cells) <= cfg.header_row:
        raise ValueError("missing header")
    raw_header = list(cells[cfg.header_row])
    while raw_header and (raw_header[-1] is None or str(raw_header[-1]).strip() == ""):
        raw_header.pop()
    headers = [str(v).strip() if v is not None else "" for v in raw_header]
    if not headers or "" in headers or len(set(headers)) != len(headers):
        raise ValueError("empty or duplicate column header")
    if missing := set(required) - set(headers):
        raise ValueError(f"missing columns: {sorted(missing)}")
    rows = cells[cfg.header_row + 1 :]
    while rows and all(x is None or str(x).strip() == "" for x in rows[-1]):
        rows.pop()
    if not rows:
        raise ValueError("empty table")
    width = len(headers)
    for row in rows:
        if cfg.file_format == "xlsx":
            items = list(row)
            if len(items) < width:
                items.extend([None] * (width - len(items)))
            elif len(items) > width:
                if any(x is not None and str(x).strip() != "" for x in items[width:]):
                    raise ValueError("XLSX row wider than header")
                items = items[:width]
            yield dict(zip(headers, items, strict=True))
        else:
            yield dict(zip(headers, row, strict=True))


def finite(value):
    if value is None:
        raise ValueError("missing number")
    try:
        number = float(value)
    except (TypeError, OverflowError) as exc:
        raise ValueError(f"invalid number: {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number
