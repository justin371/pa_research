"""Offline OHLCV and optional metadata loaders with strict causal slicing."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from pa_research_backtest.contracts import load_prices as _load_single_csv_prices
from pa_research_screener.models import SymbolMetadata


def _normalise_date(value: str | pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts.normalize()


def _load_parquet(path: Path, default_symbol: str | None = None) -> pd.DataFrame:
    try:
        frame = pd.read_parquet(path)
    except ImportError as exc:
        raise ValueError(
            f"cannot read parquet file {path}: optional parquet engine (pyarrow/fastparquet) is not installed"
        ) from exc
    if "Date" not in frame.columns and frame.index.name and str(frame.index.name).lower() in {
        "date",
        "datetime",
        "timestamp",
    }:
        frame = frame.reset_index()
    # Reuse the exact canonical OHLCV validation by serializing through column checks.
    from pa_research_backtest.contracts import _normalise_price_columns

    frame = _normalise_price_columns(frame)
    missing = sorted({"Date", "Open", "High", "Low", "Close"} - set(frame.columns))
    if missing:
        raise ValueError(f"parquet {path} is missing required columns: {missing}")
    if "Symbol" not in frame.columns:
        symbol = (default_symbol or path.stem).strip().upper()
        if not symbol:
            raise ValueError(f"parquet {path} has no Symbol column")
        frame["Symbol"] = symbol
    else:
        frame["Symbol"] = frame["Symbol"].astype(str).str.strip().str.upper()
    frame["Date"] = pd.to_datetime(frame["Date"], errors="coerce")
    if frame["Date"].dt.tz is not None:
        frame["Date"] = frame["Date"].dt.tz_localize(None)
    if frame["Date"].isna().any():
        raise ValueError(f"parquet {path} contains invalid Date values")
    if "Volume" not in frame.columns:
        frame["Volume"] = 0.0
    for column in ("Open", "High", "Low", "Close", "Volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if not np.isfinite(
        frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(dtype=float)
    ).all():
        raise ValueError(f"parquet {path} contains non-finite OHLCV values")
    invalid = (
        (frame[["Open", "High", "Low", "Close"]] <= 0).any(axis=1)
        | (frame["High"] < frame[["Open", "Close", "Low"]].max(axis=1))
        | (frame["Low"] > frame[["Open", "Close", "High"]].min(axis=1))
        | (frame["Volume"] < 0)
    )
    if invalid.any():
        raise ValueError(f"parquet {path} contains invalid OHLCV rows")
    frame["Date"] = frame["Date"].dt.normalize()
    if frame.duplicated(subset=["Symbol", "Date"], keep=False).any():
        raise ValueError(f"parquet {path} contains duplicate Symbol/Date rows")
    return frame.sort_values(["Symbol", "Date"]).set_index("Date")


def load_ohlcv_universe(
    source: str | Path,
    *,
    symbols: Iterable[str] | None = None,
    default_symbol: str | None = None,
) -> dict[str, pd.DataFrame]:
    """Load local offline OHLCV data from a CSV, Parquet, SQLite cache DB, or directory.

    Returns a dictionary mapping upper-case Symbol -> Date-indexed DataFrame with
    columns ``Open, High, Low, Close, Volume`` sorted ascending by Date.
    """
    path = Path(source).resolve()
    if not path.exists():
        raise FileNotFoundError(f"OHLCV source does not exist: {path}")
    if path.is_file() and path.suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
        from pa_research_screener.cache_store import load_universe_from_cache

        return load_universe_from_cache(
            path,
            symbols=list(symbols) if symbols is not None else None,
        )

    symbol_filter = (
        {s.strip().upper() for s in symbols if s.strip()} if symbols is not None else None
    )

    frames: list[pd.DataFrame] = []
    if path.is_dir():
        files = sorted(
            item
            for item in path.iterdir()
            if item.is_file() and item.suffix.lower() in {".csv", ".parquet"}
        )
        if not files:
            raise ValueError(f"no .csv or .parquet OHLCV files found in directory: {path}")
        for item in files:
            inferred_symbol = item.stem.strip().upper()
            if item.suffix.lower() == ".parquet":
                frames.append(_load_parquet(item, default_symbol=inferred_symbol))
            else:
                frames.append(_load_single_csv_prices(item, default_symbol=inferred_symbol))
    elif path.suffix.lower() == ".parquet":
        frames.append(_load_parquet(path, default_symbol=default_symbol))
    else:
        inferred = default_symbol or path.stem.strip().upper()
        frames.append(_load_single_csv_prices(path, default_symbol=inferred))

    combined = pd.concat(frames, axis=0)
    if combined.empty:
        raise ValueError("loaded OHLCV dataset is empty")

    universe: dict[str, pd.DataFrame] = {}
    for sym, group in combined.groupby("Symbol", sort=True):
        sym_upper = str(sym).strip().upper()
        if symbol_filter is not None and sym_upper not in symbol_filter:
            continue
        cleaned = group[["Open", "High", "Low", "Close", "Volume"]].copy()
        cleaned = cleaned.sort_index()
        if cleaned.index.duplicated().any():
            raise ValueError(f"duplicate dates found for symbol {sym_upper} across input files")
        universe[sym_upper] = cleaned

    if not universe:
        raise ValueError("no matching symbols found in OHLCV source")
    return universe


def slice_as_of(symbol_bars: pd.DataFrame, as_of_date: str | pd.Timestamp) -> pd.DataFrame:
    """Strictly slice completed bars with ``Date <= as_of_date`` (zero future lookahead)."""
    cutoff = _normalise_date(as_of_date)
    sliced = symbol_bars.loc[symbol_bars.index <= cutoff].copy()
    return sliced


def resolve_as_of_date(
    universe: dict[str, pd.DataFrame], as_of_date: str | None = None
) -> pd.Timestamp:
    """Resolve an explicit as_of_date or default to the latest common/available date."""
    if as_of_date:
        return _normalise_date(as_of_date)
    latest_dates = [df.index.max() for df in universe.values() if not df.empty]
    if not latest_dates:
        raise ValueError("cannot resolve as_of_date from an empty universe")
    return _normalise_date(max(latest_dates))


def compute_earnings_within_3_sessions(
    as_of_date: str | pd.Timestamp,
    next_earnings_date: str | None,
) -> str:
    """Conservatively check if an earnings date falls within the next 3 weekday sessions."""
    if not next_earnings_date:
        return "unknown"
    try:
        as_of = _normalise_date(as_of_date)
        earnings = _normalise_date(next_earnings_date)
    except (TypeError, ValueError):
        return "unknown"
    if earnings < as_of:
        return "no"
    # Count business days (Mon-Fri) between as_of (exclusive) and earnings (inclusive).
    sessions = len(pd.bdate_range(as_of + pd.Timedelta(days=1), earnings))
    return "yes" if 0 <= sessions <= 3 else "no"


def load_metadata_csv(
    path: str | Path | None,
    *,
    as_of_date: str | pd.Timestamp,
) -> dict[str, SymbolMetadata]:
    """Load optional per-symbol metadata (market cap, earnings date, sector)."""
    if path is None:
        return {}
    meta_path = Path(path).resolve()
    if not meta_path.is_file():
        raise FileNotFoundError(f"metadata CSV does not exist: {meta_path}")
    frame = pd.read_csv(meta_path)
    frame.columns = [str(col).strip().lower() for col in frame.columns]
    if "symbol" not in frame.columns:
        raise ValueError("metadata CSV must contain a 'symbol' column")

    result: dict[str, SymbolMetadata] = {}
    for row in frame.to_dict(orient="records"):
        sym = str(row.get("symbol", "")).strip().upper()
        if not sym:
            continue
        raw_cap = row.get("market_cap_usd")
        cap: float | None = None
        if raw_cap is not None and str(raw_cap).strip() != "":
            parsed = float(raw_cap)
            if math.isfinite(parsed) and parsed > 0:
                cap = parsed
        raw_earn = row.get("next_earnings_date")
        next_earn = (
            str(raw_earn).strip()
            if raw_earn is not None and not pd.isna(raw_earn) and str(raw_earn).strip() != ""
            else None
        )
        within_3 = compute_earnings_within_3_sessions(as_of_date, next_earn)
        raw_event = row.get("event_context")
        if raw_event is not None and not pd.isna(raw_event) and str(raw_event).strip():
            event_ctx = str(raw_event).strip()
        elif within_3 == "yes":
            event_ctx = f"earnings_adjacent:{next_earn}"
        elif within_3 == "no":
            event_ctx = "ordinary_non_event"
        else:
            event_ctx = "event_context_pending"

        def _text(key: str, default: str) -> str:
            val = row.get(key)
            if val is None or (isinstance(val, float) and math.isnan(val)):
                return default
            text = str(val).strip()
            return text if text else default

        result[sym] = SymbolMetadata(
            symbol=sym,
            market_cap_usd=cap,
            market_cap_as_of=_text("market_cap_as_of", ""),
            market_cap_source=_text("market_cap_source", "user_metadata_csv"),
            next_earnings_date=next_earn,
            earnings_within_3_sessions=within_3,
            sector=_text("sector", "unknown"),
            sector_state=_text("sector_state", "unknown").lower(),
            market_state=_text("market_state", "unknown").lower(),
            event_context=event_ctx,
        )
    return result
