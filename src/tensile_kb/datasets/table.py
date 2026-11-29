"""Read a single immutable table snapshot; retain the source cells for provenance."""

import csv
import io
import math
from contextlib import closing


def read_rows(data, cfg, required):
    if cfg.file_format == "csv":
        cells = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True))
    else:
        import openpyxl

        with closing(
            openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ) as book:
            sheet = book[cfg.sheet_name] if cfg.sheet_name else book.active
            sheet.reset_dimensions()
            cells = list(sheet.values)
    if len(cells) <= cfg.header_row:
        raise ValueError("missing header")
    headers = [str(v).strip() if v is not None else "" for v in cells[cfg.header_row]]
    if "" in headers or len(set(headers)) != len(headers):
        raise ValueError("empty or duplicate column header")
    if missing := set(required) - set(headers):
        raise ValueError(f"missing columns: {sorted(missing)}")
    rows = cells[cfg.header_row + 1 :]
    while rows and all(x is None or str(x).strip() == "" for x in rows[-1]):
        rows.pop()
    if not rows:
        raise ValueError("empty table")
    for row in rows:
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
