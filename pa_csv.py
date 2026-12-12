"""CSV structure checks shared by the research input readers."""

import csv
from typing import Iterable, Iterator


def checked_columns(names: Iterable[str], kind: str) -> list[str]:
    columns = [name.strip() for name in names]
    if not columns or "" in columns:
        raise ValueError(f"{kind} CSV contains an empty column name")
    seen = set()
    for name in columns:
        if name in seen:
            raise ValueError(f"duplicate {kind} columns: {name}")
        seen.add(name)
    return columns


def ohlcv_rows(lines: Iterable[str]) -> Iterator[dict[str, str]]:
    """Read canonical OHLCV without silently overwriting duplicate fields."""
    reader = csv.reader(lines, strict=True)
    try:
        columns = checked_columns(next(reader, []), "price")
        missing = {"Symbol", "Date", "Open", "High", "Low", "Close", "Volume"} - set(columns)
        if missing:
            raise ValueError(f"price CSV missing required OHLCV columns: {sorted(missing)}")
        for row in reader:
            if not row:
                continue
            if len(row) != len(columns):
                raise ValueError(f"price CSV line {reader.line_num}: expected {len(columns)} fields, got {len(row)}")
            yield dict(zip(columns, row))
    except csv.Error as exc:
        raise ValueError(f"malformed price CSV at line {reader.line_num}: {exc}") from exc
