"""Read-only public Daily OHLCV market data fetcher (strictly no broker/order/execution APIs).

Supports Yahoo Finance v8 public chart JSON and Stooq CSV fallback using Python stdlib only.
Detects offline/sandboxed environments gracefully so callers can fall back to TradingView browser.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO
import json
import math
from pathlib import Path
from typing import Any, Sequence
import urllib.error
import urllib.request

import pandas as pd


_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


class MarketFetchNetworkError(RuntimeError):
    """Raised when outbound public market data requests are blocked or unreachable."""


@dataclass(frozen=True)
class FetchResult:
    universe: dict[str, pd.DataFrame]
    succeeded: list[str]
    failed: dict[str, str]
    source_used: dict[str, str]
    fetched_at: str


def _http_get_text(url: str, *, timeout_sec: float = 12.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_yahoo_chart_json(payload: dict[str, Any], symbol: str) -> pd.DataFrame:
    """Parse Yahoo Finance v8 chart JSON into a validated Date-indexed OHLCV DataFrame."""
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise ValueError(f"Yahoo error for {symbol}: {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise ValueError(f"Yahoo returned empty result for {symbol}")
    item = results[0]
    timestamps = item.get("timestamp") or []
    quotes = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quotes.get("open") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    closes = quotes.get("close") or []
    volumes = quotes.get("volume") or []

    rows: list[dict[str, Any]] = []
    for ts, o, h, l, c, v in zip(timestamps, opens, highs, lows, closes, volumes):
        if None in (ts, o, h, l, c):
            continue
        o_f, h_f, l_f, c_f = float(o), float(h), float(l), float(c)
        v_f = float(v) if v is not None else 0.0
        if not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
            continue
        if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
            continue
        # Clamp tiny vendor rounding noise where high < max(o,c) by < 1e-6.
        hi = max(h_f, o_f, c_f)
        lo = min(l_f, o_f, c_f)
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
        rows.append({"Date": dt, "Open": o_f, "High": hi, "Low": lo, "Close": c_f, "Volume": v_f})

    if not rows:
        raise ValueError(f"Yahoo returned no valid OHLCV rows for {symbol}")
    frame = pd.DataFrame(rows)
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.normalize()
    frame = frame.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date")
    return frame


def parse_stooq_csv(text: str, symbol: str) -> pd.DataFrame:
    """Parse Stooq daily OHLCV CSV text into a validated Date-indexed DataFrame."""
    reader = csv.DictReader(StringIO(text.strip()))
    rows: list[dict[str, Any]] = []
    for row in reader:
        try:
            dt = row.get("Date", "").strip()
            o_f = float(row["Open"])
            h_f = float(row["High"])
            l_f = float(row["Low"])
            c_f = float(row["Close"])
            v_f = float(row.get("Volume") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not dt or not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
            continue
        if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
            continue
        rows.append(
            {
                "Date": dt,
                "Open": o_f,
                "High": max(h_f, o_f, c_f),
                "Low": min(l_f, o_f, c_f),
                "Close": c_f,
                "Volume": v_f,
            }
        )
    if not rows:
        raise ValueError(f"Stooq returned no valid OHLCV rows for {symbol}")
    frame = pd.DataFrame(rows)
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.normalize()
    frame = frame.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date")
    return frame


def fetch_symbol_daily_ohlcv(
    symbol: str,
    *,
    source: str = "auto",
    lookback_range: str = "3y",
    timeout_sec: float = 12.0,
) -> tuple[pd.DataFrame, str]:
    """Fetch read-only Daily OHLCV for one US equity from Yahoo Finance or Stooq."""
    clean = symbol.strip().upper()
    yahoo_sym = clean.replace(".", "-")
    stooq_sym = clean.lower().replace(".", "-")
    order = ["yahoo", "stooq"] if source == "auto" else [source]

    last_exc: Exception | None = None
    for provider in order:
        try:
            if provider == "yahoo":
                url = (
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_sym}"
                    f"?range={lookback_range}&interval=1d&events=div,splits"
                )
                payload = json.loads(_http_get_text(url, timeout_sec=timeout_sec))
                return parse_yahoo_chart_json(payload, clean), "yahoo_chart_v8"
            if provider == "stooq":
                url = f"https://stooq.com/q/d/l/?s={stooq_sym}.us&i=d"
                text = _http_get_text(url, timeout_sec=timeout_sec)
                return parse_stooq_csv(text, clean), "stooq_daily_csv"
            raise ValueError(f"unsupported market data source: {provider!r}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
        except Exception as exc:
            last_exc = exc

    assert last_exc is not None
    raise last_exc


def fetch_universe_daily_ohlcv(
    symbols: Sequence[str],
    *,
    source: str = "auto",
    lookback_range: str = "3y",
    max_workers: int = 8,
    timeout_sec: float = 12.0,
) -> FetchResult:
    """Concurrently fetch read-only Daily OHLCV across a symbol universe.

    Probes the first symbol synchronously so sandboxed/blocked environments fail fast
    with ``MarketFetchNetworkError`` instead of hammering dozens of requests.
    """
    ordered = [s.strip().upper() for s in symbols if s.strip()]
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not ordered:
        return FetchResult({}, [], {}, {}, fetched_at)

    universe: dict[str, pd.DataFrame] = {}
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    source_used: dict[str, str] = {}

    # Fail-fast connectivity probe on the first symbol.
    first = ordered[0]
    try:
        df0, prov0 = fetch_symbol_daily_ohlcv(
            first, source=source, lookback_range=lookback_range, timeout_sec=timeout_sec
        )
        universe[first] = df0
        succeeded.append(first)
        source_used[first] = prov0
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MarketFetchNetworkError(
            f"Outbound read-only market data fetch is unreachable ({exc}). "
            "If running in a network-sandboxed terminal, use the TradingView browser screener "
            "fallback (`web-init` -> browser inspection -> `web-select`)."
        ) from exc
    except Exception as exc:
        failed[first] = str(exc)

    remaining = ordered[1:]
    if remaining:
        workers = max(1, min(max_workers, len(remaining)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    fetch_symbol_daily_ohlcv,
                    sym,
                    source=source,
                    lookback_range=lookback_range,
                    timeout_sec=timeout_sec,
                ): sym
                for sym in remaining
            }
            for fut in as_completed(future_map):
                sym = future_map[fut]
                try:
                    df, prov = fut.result()
                    universe[sym] = df
                    succeeded.append(sym)
                    source_used[sym] = prov
                except Exception as exc:
                    failed[sym] = str(exc)

    succeeded.sort()
    return FetchResult(
        universe=universe,
        succeeded=succeeded,
        failed=failed,
        source_used=source_used,
        fetched_at=fetched_at,
    )


def save_fetched_universe_csv(
    universe: dict[str, pd.DataFrame],
    output_csv: str | Path,
) -> Path:
    """Save fetched Daily OHLCV into a reproducible combined CSV snapshot."""
    dest = Path(output_csv)
    dest.parent.mkdir(parents=True, exist_ok=True)
    frames: list[pd.DataFrame] = []
    for sym in sorted(universe.keys()):
        df = universe[sym].copy()
        df = df.reset_index()
        df["Date"] = pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d")
        df["Symbol"] = sym
        frames.append(df[["Symbol", "Date", "Open", "High", "Low", "Close", "Volume"]])
    combined = pd.concat(frames, axis=0, ignore_index=True) if frames else pd.DataFrame(
        columns=["Symbol", "Date", "Open", "High", "Low", "Close", "Volume"]
    )
    combined.to_csv(dest, index=False)
    return dest
