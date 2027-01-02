"""Incremental local SQLite OHLCV & earnings cache store (stdlib sqlite3, zero extra deps).

Supports fast offline screening across hundreds of US stocks (<1s load), incremental
daily updates (fetching only recent delta bars), and strict causal `<= as_of_date` reads.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import math
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Iterator, Mapping, Sequence

import pandas as pd

from pa_research_screener.data_loader import (
    compute_earnings_within_3_sessions,
    load_ohlcv_universe,
)
from pa_research_screener.models import SymbolMetadata


DEFAULT_CACHE_DB = Path.home() / ".pa_research" / "ohlcv_cache.sqlite"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_bars (
    symbol TEXT NOT NULL,
    bar_date TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'unknown',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, bar_date)
);

CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars (bar_date);

CREATE TABLE IF NOT EXISTS symbol_metadata (
    symbol TEXT PRIMARY KEY,
    sector TEXT NOT NULL DEFAULT 'unknown',
    sector_etf TEXT NOT NULL DEFAULT '',
    market_cap_usd REAL,
    next_earnings_date TEXT,
    event_context TEXT NOT NULL DEFAULT 'event_context_pending',
    updated_at TEXT NOT NULL
);
"""


@contextmanager
def _connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    path = Path(db_path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.executescript(_SCHEMA_SQL)
        yield conn
    finally:
        conn.close()


def upsert_symbol_bars(
    db_path: str | Path,
    symbol: str,
    bars: pd.DataFrame,
    *,
    source: str = "unknown",
) -> int:
    """Upsert validated Daily OHLCV bars for one symbol into SQLite cache."""
    if bars is None or bars.empty:
        return 0
    sym = symbol.strip().upper()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows: list[tuple[Any, ...]] = []
    for idx, row in bars.iterrows():
        dt = pd.Timestamp(idx).strftime("%Y-%m-%d")
        o_f = float(row["Open"])
        h_f = float(row["High"])
        l_f = float(row["Low"])
        c_f = float(row["Close"])
        v_f = float(row.get("Volume", 0.0) or 0.0)
        if not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
            continue
        if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
            continue
        rows.append((sym, dt, o_f, max(h_f, o_f, c_f), min(l_f, o_f, c_f), c_f, v_f, source, now_iso))

    if not rows:
        return 0
    with _connect(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO daily_bars (symbol, bar_date, open, high, low, close, volume, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, bar_date) DO UPDATE SET
                open=excluded.open,
                high=excluded.high,
                low=excluded.low,
                close=excluded.close,
                volume=excluded.volume,
                source=excluded.source,
                updated_at=excluded.updated_at
            """,
            rows,
        )
        conn.commit()
    return len(rows)


def upsert_universe_bars(
    db_path: str | Path,
    universe: Mapping[str, pd.DataFrame],
    *,
    source_by_symbol: Mapping[str, str] | None = None,
    default_source: str = "unknown",
) -> dict[str, int]:
    """Batch upsert a dict of Symbol -> OHLCV DataFrame in a single transaction."""
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    src_map = source_by_symbol or {}
    total_rows = 0
    symbols_written = 0
    batch: list[tuple[Any, ...]] = []
    for sym, bars in universe.items():
        if bars is None or bars.empty:
            continue
        clean_sym = sym.strip().upper()
        src = src_map.get(clean_sym, default_source)
        sym_count = 0
        for idx, row in bars.iterrows():
            dt = pd.Timestamp(idx).strftime("%Y-%m-%d")
            o_f = float(row["Open"])
            h_f = float(row["High"])
            l_f = float(row["Low"])
            c_f = float(row["Close"])
            v_f = float(row.get("Volume", 0.0) or 0.0)
            if not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
                continue
            if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
                continue
            batch.append(
                (clean_sym, dt, o_f, max(h_f, o_f, c_f), min(l_f, o_f, c_f), c_f, v_f, src, now_iso)
            )
            sym_count += 1
        if sym_count:
            symbols_written += 1
            total_rows += sym_count

    if batch:
        with _connect(db_path) as conn:
            conn.executemany(
                """
                INSERT INTO daily_bars (symbol, bar_date, open, high, low, close, volume, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, bar_date) DO UPDATE SET
                    open=excluded.open,
                    high=excluded.high,
                    low=excluded.low,
                    close=excluded.close,
                    volume=excluded.volume,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                batch,
            )
            conn.commit()
    return {"symbols_written": symbols_written, "rows_upserted": total_rows}


def import_csv_to_cache(
    db_path: str | Path,
    source_path: str | Path,
    *,
    symbols: Iterable[str] | None = None,
    source_label: str = "local_csv_import",
) -> dict[str, int]:
    """Import an offline OHLCV CSV/Parquet/directory directly into the SQLite cache."""
    universe = load_ohlcv_universe(source_path, symbols=symbols)
    return upsert_universe_bars(db_path, universe, default_source=source_label)


def get_latest_bar_dates(
    db_path: str | Path,
    symbols: Sequence[str] | None = None,
) -> dict[str, str]:
    """Return mapping of symbol -> latest cached bar_date ('YYYY-MM-DD')."""
    path = Path(db_path).expanduser()
    if not path.is_file():
        return {}
    with _connect(path) as conn:
        if symbols:
            clean = [s.strip().upper() for s in symbols if s.strip()]
            if not clean:
                return {}
            placeholders = ",".join("?" for _ in clean)
            cur = conn.execute(
                f"SELECT symbol, MAX(bar_date) FROM daily_bars WHERE symbol IN ({placeholders}) GROUP BY symbol",
                clean,
            )
        else:
            cur = conn.execute("SELECT symbol, MAX(bar_date) FROM daily_bars GROUP BY symbol")
        return {str(sym): str(dt) for sym, dt in cur.fetchall() if dt}


def get_earliest_bar_dates(
    db_path: str | Path,
    symbols: Sequence[str] | None = None,
) -> dict[str, str]:
    """Return mapping of symbol -> earliest cached bar_date ('YYYY-MM-DD')."""
    path = Path(db_path).expanduser()
    if not path.is_file():
        return {}
    with _connect(path) as conn:
        if symbols:
            clean = [s.strip().upper() for s in symbols if s.strip()]
            if not clean:
                return {}
            placeholders = ",".join("?" for _ in clean)
            cur = conn.execute(
                f"SELECT symbol, MIN(bar_date) FROM daily_bars WHERE symbol IN ({placeholders}) GROUP BY symbol",
                clean,
            )
        else:
            cur = conn.execute("SELECT symbol, MIN(bar_date) FROM daily_bars GROUP BY symbol")
        return {str(sym): str(dt) for sym, dt in cur.fetchall() if dt}


def load_universe_from_cache(
    db_path: str | Path,
    *,
    symbols: Sequence[str] | None = None,
    as_of_date: str | None = None,
) -> dict[str, pd.DataFrame]:
    """Load cached OHLCV bars strictly <= as_of_date into Symbol -> DataFrame dict."""
    path = Path(db_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"OHLCV cache database does not exist: {path}")

    clauses: list[str] = []
    params: list[Any] = []
    if symbols:
        clean = sorted({s.strip().upper() for s in symbols if s.strip()})
        if not clean:
            return {}
        placeholders = ",".join("?" for _ in clean)
        clauses.append(f"symbol IN ({placeholders})")
        params.extend(clean)
    if as_of_date:
        cutoff = pd.Timestamp(as_of_date).strftime("%Y-%m-%d")
        clauses.append("bar_date <= ?")
        params.append(cutoff)

    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    query = (
        f"SELECT symbol, bar_date, open, high, low, close, volume "
        f"FROM daily_bars{where_sql} ORDER BY symbol, bar_date"
    )
    with _connect(path) as conn:
        frame = pd.read_sql_query(query, conn, params=params)

    if frame.empty:
        return {}
    frame["Date"] = pd.to_datetime(frame["bar_date"]).dt.normalize()
    frame = frame.rename(
        columns={
            "open": "Open",
            "high": "High",
            "low": "Low",
            "close": "Close",
            "volume": "Volume",
        }
    )
    universe: dict[str, pd.DataFrame] = {}
    for sym, group in frame.groupby("symbol", sort=True):
        sub = group.set_index("Date")[["Open", "High", "Low", "Close", "Volume"]].sort_index()
        universe[str(sym)] = sub
    return universe


def upsert_earnings_dates(
    db_path: str | Path,
    earnings_by_symbol: Mapping[str, str],
    *,
    sector_map: Mapping[str, tuple[str, str]] | None = None,
) -> int:
    """Persist upcoming earnings dates (and optional sector info) into symbol_metadata."""
    if not earnings_by_symbol:
        return 0
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sec_map = sector_map or {}
    rows: list[tuple[Any, ...]] = []
    for sym, earn_dt in earnings_by_symbol.items():
        clean_sym = sym.strip().upper()
        clean_dt = str(earn_dt).strip()
        if not clean_sym or not clean_dt:
            continue
        sec_name, sec_etf = sec_map.get(clean_sym, ("unknown", ""))
        rows.append((clean_sym, sec_name, sec_etf, clean_dt, f"earnings_calendar:{clean_dt}", now_iso))
    if not rows:
        return 0
    with _connect(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO symbol_metadata (symbol, sector, sector_etf, next_earnings_date, event_context, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                sector=CASE WHEN excluded.sector != 'unknown' THEN excluded.sector ELSE symbol_metadata.sector END,
                sector_etf=CASE WHEN excluded.sector_etf != '' THEN excluded.sector_etf ELSE symbol_metadata.sector_etf END,
                next_earnings_date=excluded.next_earnings_date,
                event_context=excluded.event_context,
                updated_at=excluded.updated_at
            """,
            rows,
        )
        conn.commit()
    return len(rows)


def load_cached_metadata(
    db_path: str | Path,
    *,
    as_of_date: str | pd.Timestamp,
) -> dict[str, SymbolMetadata]:
    """Load cached per-symbol metadata and evaluate 3-session earnings exclusion as of date."""
    path = Path(db_path).expanduser()
    if not path.is_file():
        return {}
    with _connect(path) as conn:
        cur = conn.execute(
            "SELECT symbol, sector, market_cap_usd, next_earnings_date, event_context FROM symbol_metadata"
        )
        rows = cur.fetchall()
    result: dict[str, SymbolMetadata] = {}
    for sym, sector, mcap, next_earn, ev_ctx in rows:
        clean_sym = str(sym).strip().upper()
        within_3 = compute_earnings_within_3_sessions(as_of_date, next_earn)
        if within_3 == "yes":
            resolved_ev = f"earnings_adjacent:{next_earn}"
        elif within_3 == "no" and (not ev_ctx or ev_ctx == "event_context_pending"):
            resolved_ev = "ordinary_non_event"
        else:
            resolved_ev = str(ev_ctx or "event_context_pending")
        result[clean_sym] = SymbolMetadata(
            symbol=clean_sym,
            market_cap_usd=float(mcap) if mcap is not None else None,
            market_cap_source="sqlite_cache" if mcap is not None else "unavailable",
            next_earnings_date=str(next_earn) if next_earn else None,
            earnings_within_3_sessions=within_3,
            sector=str(sector or "unknown"),
            event_context=resolved_ev,
        )
    return result


def get_cache_stats(db_path: str | Path) -> dict[str, Any]:
    """Return compact diagnostic summary of the local SQLite OHLCV cache."""
    path = Path(db_path).expanduser()
    if not path.is_file():
        return {"exists": False, "path": str(path), "symbol_count": 0, "bar_count": 0}
    with _connect(path) as conn:
        sym_count, bar_count, min_dt, max_dt = conn.execute(
            "SELECT COUNT(DISTINCT symbol), COUNT(*), MIN(bar_date), MAX(bar_date) FROM daily_bars"
        ).fetchone()
        meta_count = conn.execute("SELECT COUNT(*) FROM symbol_metadata").fetchone()[0]
    return {
        "exists": True,
        "path": str(path.resolve()),
        "symbol_count": int(sym_count or 0),
        "bar_count": int(bar_count or 0),
        "min_date": min_dt,
        "max_date": max_dt,
        "metadata_count": int(meta_count or 0),
    }
