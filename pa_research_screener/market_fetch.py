"""Read-only Daily OHLCV & earnings calendar fetcher (Futu WebAPI/OpenD, Tiingo, Polygon, Yahoo, Stooq).

Strictly read-only quote & calendar retrieval: uses Futu ``OpenQuoteContext`` / read-only REST
endpoints only and never connects to trade/order execution contexts.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import base64
import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
from io import StringIO
import json
import math
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
import uuid

import pandas as pd


from pa_research_screener.futu_oauth import (
    DEFAULT_OAUTH_TOKEN_FILE,
    get_valid_futu_access_token,
)

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


class MarketFetchNetworkError(RuntimeError):
    """Raised when market data endpoints or local Futu OpenD are unreachable."""


@dataclass(frozen=True)
class FetchResult:
    universe: dict[str, pd.DataFrame]
    succeeded: list[str]
    failed: dict[str, str]
    source_used: dict[str, str]
    fetched_at: str


def normalize_futu_code(symbol: str, default_market: str = "US") -> str:
    """Convert a plain ticker like 'AAPL' into 'US.AAPL' while preserving explicit prefixes."""
    clean = symbol.strip().upper()
    if not clean:
        raise ValueError("symbol must be non-empty")
    if "." in clean:
        prefix, rest = clean.split(".", 1)
        if prefix in {"US", "HK", "SH", "SZ", "SG", "JP"} and rest:
            return f"{prefix}.{rest}"
    return f"{default_market.strip().upper()}.{clean}"


def strip_market_prefix(code: str) -> str:
    """Normalize 'US.AAPL' back to canonical symbol 'AAPL' for screener outputs."""
    clean = code.strip().upper()
    if "." in clean:
        prefix, rest = clean.split(".", 1)
        if prefix in {"US", "HK", "SH", "SZ", "SG", "JP"} and rest:
            return rest
    return clean


def parse_futu_kline_df(kline_df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Convert Futu request_history_kline DataFrame into a validated Date-indexed OHLCV frame."""
    if kline_df is None or kline_df.empty:
        raise ValueError(f"Futu returned empty kline data for {symbol}")
    col_map = {str(c).strip().lower(): c for c in kline_df.columns}
    time_col = col_map.get("time_key") or col_map.get("date")
    if not time_col:
        raise ValueError(f"Futu kline for {symbol} is missing time_key column")

    rows: list[dict[str, Any]] = []
    for rec in kline_df.to_dict(orient="records"):
        raw_dt = str(rec.get(time_col, "")).strip()
        if not raw_dt:
            continue
        dt_part = raw_dt.split(" ", 1)[0]
        try:
            o_f = float(rec[col_map["open"]])
            h_f = float(rec[col_map["high"]])
            l_f = float(rec[col_map["low"]])
            c_f = float(rec[col_map["close"]])
            v_f = float(rec.get(col_map.get("volume", "volume"), 0.0) or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
            continue
        if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
            continue
        rows.append(
            {
                "Date": dt_part,
                "Open": o_f,
                "High": max(h_f, o_f, c_f),
                "Low": min(l_f, o_f, c_f),
                "Close": c_f,
                "Volume": v_f,
            }
        )
    if not rows:
        raise ValueError(f"Futu returned no valid OHLCV rows for {symbol}")
    frame = pd.DataFrame(rows)
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.normalize()
    frame = frame.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date")
    return frame


def fetch_universe_from_futu(
    symbols: Sequence[str],
    *,
    host: str | None = None,
    port: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 900,
    default_market: str = "US",
    autype: str = "qfq",
    pace_sec: float = 0.05,
) -> FetchResult:
    """Fetch read-only Daily OHLCV bars from a running local Futu OpenD instance.

    Uses ``OpenQuoteContext.request_history_kline`` only (max_count=1000 fetches ~4 years
    of Daily bars per symbol in a single request). Never touches trade contexts.
    """
    try:
        from futu import AuType, KLType, OpenQuoteContext, RET_OK
    except ImportError as exc:
        raise MarketFetchNetworkError(
            "futu-api package is not installed; install `futu-api` to use --source futu"
        ) from exc

    resolved_host = host or os.environ.get("FUTU_OPEND_HOST", "127.0.0.1")
    resolved_port = int(port if port is not None else os.environ.get("FUTU_OPEND_PORT", "11111"))
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    end_dt = date.fromisoformat(end_date) if end_date else date.today()
    start_dt = (
        date.fromisoformat(start_date)
        if start_date
        else end_dt - timedelta(days=max(90, lookback_days))
    )
    start_str = start_dt.isoformat()
    end_str = end_dt.isoformat()

    autype_map = {
        "qfq": AuType.QFQ,
        "hfq": AuType.HFQ,
        "none": AuType.NONE,
    }
    fu_autype = autype_map.get(autype.strip().lower(), AuType.QFQ)

    ordered = [s.strip().upper() for s in symbols if s.strip()]
    if not ordered:
        return FetchResult({}, [], {}, {}, fetched_at)

    # Fast-fail TCP reachability check so we don't hang 30+s in futu's internal retry loop.
    try:
        with socket.create_connection((resolved_host, resolved_port), timeout=1.5):
            pass
    except OSError as exc:
        raise MarketFetchNetworkError(
            f"Futu OpenD is not listening at {resolved_host}:{resolved_port} ({exc}). "
            "Start and sign in to Futu OpenD, or pass --futu-host/--futu-port."
        ) from exc

    try:
        quote_ctx = OpenQuoteContext(host=resolved_host, port=resolved_port)
    except Exception as exc:
        raise MarketFetchNetworkError(
            f"Cannot connect to Futu OpenD at {resolved_host}:{resolved_port} ({exc}). "
            "Make sure Futu OpenD is running and logged in."
        ) from exc

    universe: dict[str, pd.DataFrame] = {}
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    source_used: dict[str, str] = {}

    try:
        for idx, raw_sym in enumerate(ordered):
            futu_code = normalize_futu_code(raw_sym, default_market=default_market)
            canonical_sym = strip_market_prefix(futu_code)
            try:
                pages: list[pd.DataFrame] = []
                page_req_key = None
                for _ in range(5):
                    ret, data, page_req_key = quote_ctx.request_history_kline(
                        futu_code,
                        start=start_str,
                        end=end_str,
                        ktype=KLType.K_DAY,
                        autype=fu_autype,
                        max_count=1000,
                        page_req_key=page_req_key,
                    )
                    if ret != RET_OK:
                        msg = str(data)
                        # Brief backoff once if Futu OpenD reports a 30s rate limit.
                        if "frequency" in msg.lower() or "limit" in msg.lower() or "频" in msg:
                            time.sleep(2.0)
                            ret, data, page_req_key = quote_ctx.request_history_kline(
                                futu_code,
                                start=start_str,
                                end=end_str,
                                ktype=KLType.K_DAY,
                                autype=fu_autype,
                                max_count=1000,
                                page_req_key=page_req_key,
                            )
                        if ret != RET_OK:
                            raise RuntimeError(f"Futu OpenD error: {data}")
                    if isinstance(data, pd.DataFrame) and not data.empty:
                        pages.append(data)
                    if page_req_key is None:
                        break
                combined = pd.concat(pages, ignore_index=True) if pages else pd.DataFrame()
                df = parse_futu_kline_df(combined, canonical_sym)
                universe[canonical_sym] = df
                succeeded.append(canonical_sym)
                source_used[canonical_sym] = f"futu_opend_{resolved_host}:{resolved_port}"
            except Exception as exc:
                err_text = str(exc)
                if idx == 0 and any(
                    tok in err_text.lower()
                    for tok in ("timeout", "connect", "refused", "socket", "disconnect", "closed")
                ):
                    raise MarketFetchNetworkError(
                        f"Futu OpenD connection failed at {resolved_host}:{resolved_port}: {err_text}"
                    ) from exc
                failed[canonical_sym] = err_text
            if pace_sec > 0 and idx + 1 < len(ordered):
                time.sleep(pace_sec)
    finally:
        try:
            quote_ctx.close()
        except Exception:
            pass

    succeeded.sort()
    return FetchResult(
        universe=universe,
        succeeded=succeeded,
        failed=failed,
        source_used=source_used,
        fetched_at=fetched_at,
    )


def _http_get_text(
    url: str,
    *,
    timeout_sec: float = 12.0,
    headers: dict[str, str] | None = None,
) -> str:
    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_futu_webapi_kline_json(
    payload: dict[str, Any], symbol: str
) -> tuple[pd.DataFrame, str | None]:
    """Parse Futu OpenAPI REST `/api/v1.0/quote/{symbol}/history-kline` JSON response.

    Returns ``(ohlcv_dataframe, next_page_token_or_none)``.
    """
    code = payload.get("code", 0)
    if code != 0:
        msg = payload.get("msg") or payload.get("message") or ""
        raise ValueError(f"Futu WebAPI error for {symbol}: code={code} {msg}".strip())
    data = payload.get("data") or {}
    kline_list = data.get("kline_list") or []
    pagination = data.get("pagination") or {}
    next_token = (
        str(pagination.get("next_page_token") or "").strip()
        if pagination.get("has_more")
        else None
    )
    if next_token == "":
        next_token = None

    rows: list[dict[str, Any]] = []
    for item in kline_list:
        raw_date = item.get("date")
        dt_str = ""
        if raw_date not in (None, ""):
            digits = str(raw_date).strip()
            if len(digits) == 8 and digits.isdigit():
                dt_str = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
            else:
                dt_str = digits.split(" ", 1)[0]
        elif item.get("time_key") not in (None, ""):
            ts_val = float(item["time_key"])
            if ts_val > 1e12:
                ts_val /= 1000.0
            tz_off = int(item.get("time_zone", 0) or 0)
            dt_str = datetime.fromtimestamp(
                ts_val, tz=timezone(timedelta(hours=tz_off))
            ).strftime("%Y-%m-%d")
        if not dt_str:
            continue
        try:
            o_f = float(item["open"])
            h_f = float(item["high"])
            l_f = float(item["low"])
            c_f = float(item["close"])
            v_f = float(item.get("volume", 0.0) or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
            continue
        if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
            continue
        rows.append(
            {
                "Date": dt_str,
                "Open": o_f,
                "High": max(h_f, o_f, c_f),
                "Low": min(l_f, o_f, c_f),
                "Close": c_f,
                "Volume": v_f,
            }
        )

    if not rows:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"]), next_token
    frame = pd.DataFrame(rows)
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.normalize()
    frame = frame.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date")
    return frame, next_token


def _sign_futu_webapi_request(
    *,
    timestamp_ms: int,
    method: str,
    path: str,
    query_string: str,
    body: bytes,
    private_key_pem: bytes,
) -> str:
    """Compute Futu OpenAPI Base64 signature (auto-detects Ed25519 or RSA-SHA256)."""
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ImportError as exc:
        raise MarketFetchNetworkError(
            "cryptography package is required for Futu AppKey signing (`pip install cryptography`)."
        ) from exc

    body_part = hashlib.sha256(body).hexdigest() if body else ""
    message = f"{timestamp_ms}\n{method.upper()}\n{path}\n{query_string}\n{body_part}".encode("utf-8")
    private_key = load_pem_private_key(private_key_pem, password=None)
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        sig_bytes = private_key.sign(message)
    elif isinstance(private_key, rsa.RSAPrivateKey):
        sig_bytes = private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    else:
        raise ValueError(f"unsupported Futu private key algorithm: {type(private_key).__name__}")
    return base64.b64encode(sig_bytes).decode("ascii")


def _load_futu_private_key_pem(
    private_key_path: str | Path | None = None,
    private_key_pem: str | bytes | None = None,
) -> bytes | None:
    if private_key_pem:
        return private_key_pem.encode("utf-8") if isinstance(private_key_pem, str) else bytes(private_key_pem)
    env_pem = os.environ.get("FUTU_PRIVATE_KEY_PEM", "").strip()
    if env_pem:
        return env_pem.replace("\\n", "\n").encode("utf-8")
    raw_path = str(private_key_path or os.environ.get("FUTU_PRIVATE_KEY_PATH", "")).strip()
    if raw_path:
        key_file = Path(raw_path).expanduser().resolve()
        if not key_file.is_file():
            raise MarketFetchNetworkError(f"FUTU_PRIVATE_KEY_PATH does not exist: {key_file}")
        return key_file.read_bytes()
    return None


def _build_futu_webapi_headers(
    *,
    method: str,
    path: str,
    query_string: str,
    body: bytes = b"",
    access_token: str | None = None,
    app_key: str | None = None,
    private_key_pem: bytes | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if private_key_pem is not None:
        resolved_app_key = (app_key or access_token or "").strip()
        if not resolved_app_key:
            raise MarketFetchNetworkError(
                "FUTU_APP_KEY (or FUTU_ACCESS_TOKEN) is required when using Futu private-key signing."
            )
        ts_ms = int(time.time() * 1000)
        sig = _sign_futu_webapi_request(
            timestamp_ms=ts_ms,
            method=method,
            path=path,
            query_string=query_string,
            body=body,
            private_key_pem=private_key_pem,
        )
        headers["X-Api-Key"] = resolved_app_key
        headers["X-Timestamp"] = str(ts_ms)
        headers["X-Nonce"] = uuid.uuid4().hex
        headers["Authorization"] = sig
        return headers

    token = (access_token or "").strip()
    if not token:
        raise MarketFetchNetworkError(
            "Futu WebAPI credentials missing. Set either (FUTU_APP_KEY + FUTU_PRIVATE_KEY_PATH) "
            "or OAuth FUTU_ACCESS_TOKEN."
        )
    headers["Authorization"] = f"Bearer {token}"
    return headers


class _FutuRateLimiter:
    """Thread-safe pacer & shared cooldown for Futu WebAPI (~60 req/min, HTTP 439/-12009)."""

    def __init__(self, min_interval_sec: float = 0.0) -> None:
        self._min_interval = max(0.0, float(min_interval_sec))
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next_allowed:
                    self._next_allowed = now + self._min_interval
                    return
                wait = self._next_allowed - now
            time.sleep(min(wait, 2.0))

    def penalize(self, wait_sec: float) -> None:
        with self._lock:
            target = time.monotonic() + max(0.0, float(wait_sec))
            if target > self._next_allowed:
                self._next_allowed = target


def _is_futu_rate_limit_http(exc: urllib.error.HTTPError, body: str) -> bool:
    if exc.code in {429, 439}:
        return True
    return "-12009" in body


def fetch_symbol_from_futu_webapi(
    symbol: str,
    *,
    access_token: str | None = None,
    app_key: str | None = None,
    private_key_pem: bytes | None = None,
    base_url: str = "https://webapi.futunn.com",
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 900,
    default_market: str = "US",
    autype: str = "qfq",
    timeout_sec: float = 15.0,
    rate_limiter: _FutuRateLimiter | None = None,
    max_rate_limit_retries: int = 3,
    retry_backoff_sec: float = 16.0,
) -> pd.DataFrame:
    """Fetch Daily OHLCV for one symbol from Futu OpenAPI HTTP (`webapi.futunn.com`)."""
    futu_code = normalize_futu_code(symbol, default_market=default_market)
    canonical = strip_market_prefix(futu_code)
    end_dt = date.fromisoformat(end_date) if end_date else date.today()
    start_dt = (
        date.fromisoformat(start_date)
        if start_date
        else end_dt - timedelta(days=max(90, lookback_days))
    )
    autype_int = {"none": 0, "qfq": 1, "hfq": 2}.get(autype.strip().lower(), 1)

    frames: list[pd.DataFrame] = []
    page_token: str | None = None
    encoded_sym = urllib.parse.quote(futu_code, safe=".")
    req_path = f"/api/v1.0/quote/{encoded_sym}/history-kline"

    for _ in range(6):
        params: dict[str, Any] = {
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "ktype": 2,  # Daily
            "autype": autype_int,
            "extended_time": 0,
        }
        if page_token:
            params["page_token"] = page_token
        query = urllib.parse.urlencode(params)
        url = f"{base_url.rstrip('/')}{req_path}?{query}"

        payload: dict[str, Any] | None = None
        for attempt in range(max(0, max_rate_limit_retries) + 1):
            if rate_limiter is not None:
                rate_limiter.acquire()
            headers = _build_futu_webapi_headers(
                method="GET",
                path=req_path,
                query_string=query,
                body=b"",
                access_token=access_token,
                app_key=app_key,
                private_key_pem=private_key_pem,
            )
            try:
                raw = _http_get_text(url, timeout_sec=timeout_sec, headers=headers)
                parsed = json.loads(raw)
                if parsed.get("code") == -12009 and attempt < max_rate_limit_retries:
                    wait = retry_backoff_sec * (2**attempt)
                    if rate_limiter is not None:
                        rate_limiter.penalize(wait)
                    else:
                        time.sleep(wait)
                    continue
                payload = parsed
                break
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                if _is_futu_rate_limit_http(exc, body) and attempt < max_rate_limit_retries:
                    wait = retry_backoff_sec * (2**attempt)
                    if rate_limiter is not None:
                        rate_limiter.penalize(wait)
                    else:
                        time.sleep(wait)
                    continue
                raise

        assert payload is not None
        page_df, page_token = parse_futu_webapi_kline_json(payload, canonical)
        if not page_df.empty:
            frames.append(page_df)
        if not page_token:
            break

    if not frames:
        raise ValueError(f"Futu WebAPI returned no valid Daily OHLCV rows for {canonical}")
    combined = pd.concat(frames, axis=0)
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    return combined


def fetch_universe_from_futu_webapi(
    symbols: Sequence[str],
    *,
    access_token: str | None = None,
    app_key: str | None = None,
    private_key_path: str | Path | None = None,
    private_key_pem: str | bytes | None = None,
    base_url: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 900,
    default_market: str = "US",
    autype: str = "qfq",
    max_workers: int = 4,
    timeout_sec: float = 15.0,
    pace_sec: float | None = None,
    max_rate_limit_retries: int = 3,
    retry_backoff_sec: float = 16.0,
) -> FetchResult:
    """Concurrently fetch read-only Daily OHLCV via Futu OpenAPI REST (`webapi.futunn.com`).

    Supports both:
    - AppKey + RSA/Ed25519 private key (`FUTU_APP_KEY` + `FUTU_PRIVATE_KEY_PATH`)
    - OAuth 2.1 Bearer token (`FUTU_ACCESS_TOKEN`)
    """
    resolved_pem = _load_futu_private_key_pem(
        private_key_path=private_key_path, private_key_pem=private_key_pem
    )
    resolved_app_key = (app_key or os.environ.get("FUTU_APP_KEY", "")).strip()
    token = (access_token or os.environ.get("FUTU_ACCESS_TOKEN", "")).strip()
    oauth_base_url: str | None = None
    # Prefer stored OAuth 2.1 PKCE token (auto-refreshed) when available.
    if not token:
        oauth_token, oauth_base = get_valid_futu_access_token()
        if oauth_token:
            token = oauth_token
            oauth_base_url = oauth_base
            # When using OAuth Bearer token, do not mix with legacy private-key signing.
            resolved_pem = None

    if resolved_pem is not None:
        if not (resolved_app_key or token):
            raise MarketFetchNetworkError(
                "FUTU_PRIVATE_KEY_PATH is set but FUTU_APP_KEY is missing."
            )
    elif not token:
        raise MarketFetchNetworkError(
            "Futu WebAPI credentials are not set. Run `python scripts/pa_screener.py futu-login` "
            "(recommended OAuth 2.1 + PKCE) or set FUTU_ACCESS_TOKEN / (FUTU_APP_KEY + FUTU_PRIVATE_KEY_PATH)."
        )
    resolved_base = (
        base_url
        or oauth_base_url
        or os.environ.get("FUTU_WEBAPI_URL", "https://webapi.futunn.com")
    ).strip()
    ordered = [s.strip().upper() for s in symbols if s.strip()]
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not ordered:
        return FetchResult({}, [], {}, {}, fetched_at)

    universe: dict[str, pd.DataFrame] = {}
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    source_used: dict[str, str] = {}

    effective_pace = (
        float(pace_sec)
        if pace_sec is not None
        else (1.10 if len(ordered) > 45 else 0.15)
    )
    limiter = _FutuRateLimiter(min_interval_sec=effective_pace)

    # Fail-fast auth/connectivity probe on the first symbol.
    first = ordered[0]
    first_canon = strip_market_prefix(normalize_futu_code(first, default_market=default_market))
    try:
        df0 = fetch_symbol_from_futu_webapi(
            first,
            access_token=token,
            app_key=resolved_app_key or token,
            private_key_pem=resolved_pem,
            base_url=resolved_base,
            start_date=start_date,
            end_date=end_date,
            lookback_days=lookback_days,
            default_market=default_market,
            autype=autype,
            timeout_sec=timeout_sec,
            rate_limiter=limiter,
            max_rate_limit_retries=max_rate_limit_retries,
            retry_backoff_sec=retry_backoff_sec,
        )
        universe[first_canon] = df0
        succeeded.append(first_canon)
        source_used[first_canon] = "futu_webapi_v1"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        if exc.code in {401, 403}:
            mode = "AppKey+PrivateKey" if resolved_pem is not None else "Bearer Token"
            raise MarketFetchNetworkError(
                f"Futu WebAPI auth failed under {mode} (HTTP {exc.code}: {body}). "
                "Verify AppKey + matching PEM private key (or OAuth Bearer token with quote:read)."
            ) from exc
        failed[first_canon] = f"HTTP {exc.code}: {body}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MarketFetchNetworkError(f"Futu WebAPI unreachable ({exc}).") from exc
    except Exception as exc:
        failed[first_canon] = str(exc)

    remaining = ordered[1:]
    if remaining:
        workers = max(1, min(max_workers, len(remaining)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    fetch_symbol_from_futu_webapi,
                    sym,
                    access_token=token,
                    app_key=resolved_app_key or token,
                    private_key_pem=resolved_pem,
                    base_url=resolved_base,
                    start_date=start_date,
                    end_date=end_date,
                    lookback_days=lookback_days,
                    default_market=default_market,
                    autype=autype,
                    timeout_sec=timeout_sec,
                    rate_limiter=limiter,
                    max_rate_limit_retries=max_rate_limit_retries,
                    retry_backoff_sec=retry_backoff_sec,
                ): strip_market_prefix(normalize_futu_code(sym, default_market=default_market))
                for sym in remaining
            }
            for fut in as_completed(future_map):
                sym = future_map[fut]
                try:
                    df = fut.result()
                    universe[sym] = df
                    succeeded.append(sym)
                    source_used[sym] = "futu_webapi_v1"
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
    stripped = text.lstrip()
    if stripped.lower().startswith("<!doctype html") or stripped.lower().startswith("<html"):
        raise ValueError(
            f"Stooq returned an HTML/JS browser-verification page instead of CSV for {symbol}"
        )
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
    source: str = "yahoo",
    lookback_range: str = "3y",
    timeout_sec: float = 12.0,
) -> tuple[pd.DataFrame, str]:
    """Fetch read-only Daily OHLCV for one US equity from Yahoo Finance or Stooq."""
    clean = strip_market_prefix(symbol)
    yahoo_sym = clean.replace(".", "-")
    stooq_sym = clean.lower().replace(".", "-")
    order = ["yahoo", "stooq"] if source == "auto" else [source]

    errors: list[str] = []
    network_errors: list[Exception] = []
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
            raise ValueError(f"unsupported HTTP market data source: {provider!r}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append(f"{provider}: {exc}")
            network_errors.append(exc)
        except Exception as exc:
            errors.append(f"{provider}: {exc}")

    if network_errors and len(network_errors) == len(order):
        raise network_errors[0]
    raise RuntimeError("; ".join(errors))


def parse_tiingo_json(payload: Sequence[Mapping[str, Any]], symbol: str) -> pd.DataFrame:
    """Parse Tiingo daily prices JSON list into a validated Date-indexed OHLCV DataFrame."""
    if not isinstance(payload, list) or not payload:
        raise ValueError(f"Tiingo returned empty price array for {symbol}")
    rows: list[dict[str, Any]] = []
    for item in payload:
        raw_dt = str(item.get("date", "")).strip()
        if not raw_dt:
            continue
        dt_part = raw_dt.split("T", 1)[0].split(" ", 1)[0]
        try:
            o_raw = item.get("adjOpen") if item.get("adjOpen") is not None else item["open"]
            h_raw = item.get("adjHigh") if item.get("adjHigh") is not None else item["high"]
            l_raw = item.get("adjLow") if item.get("adjLow") is not None else item["low"]
            c_raw = item.get("adjClose") if item.get("adjClose") is not None else item["close"]
            v_raw = item.get("adjVolume") if item.get("adjVolume") is not None else item.get("volume", 0.0)
            o_f, h_f, l_f, c_f = float(o_raw), float(h_raw), float(l_raw), float(c_raw)
            v_f = float(v_raw or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
            continue
        if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
            continue
        rows.append(
            {
                "Date": dt_part,
                "Open": o_f,
                "High": max(h_f, o_f, c_f),
                "Low": min(l_f, o_f, c_f),
                "Close": c_f,
                "Volume": v_f,
            }
        )
    if not rows:
        raise ValueError(f"Tiingo returned no valid OHLCV rows for {symbol}")
    frame = pd.DataFrame(rows)
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.normalize()
    frame = frame.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date")
    return frame


def fetch_symbol_from_tiingo(
    symbol: str,
    *,
    api_key: str,
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 900,
    timeout_sec: float = 15.0,
) -> pd.DataFrame:
    """Fetch read-only Daily adjusted OHLCV for one US equity from Tiingo REST API."""
    clean = strip_market_prefix(symbol)
    tiingo_sym = clean.replace(".", "-")
    end_dt = date.fromisoformat(end_date) if end_date else date.today()
    start_dt = (
        date.fromisoformat(start_date)
        if start_date
        else end_dt - timedelta(days=max(90, lookback_days))
    )
    query = urllib.parse.urlencode(
        {
            "startDate": start_dt.isoformat(),
            "endDate": end_dt.isoformat(),
            "format": "json",
            "token": api_key,
        }
    )
    url = f"https://api.tiingo.com/tiingo/daily/{urllib.parse.quote(tiingo_sym)}/prices?{query}"
    payload = json.loads(_http_get_text(url, timeout_sec=timeout_sec, headers={"Accept": "application/json"}))
    return parse_tiingo_json(payload, clean)


def fetch_universe_from_tiingo(
    symbols: Sequence[str],
    *,
    api_key: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 900,
    max_workers: int = 6,
    timeout_sec: float = 15.0,
) -> FetchResult:
    """Concurrently fetch read-only Daily OHLCV across US equities using Tiingo."""
    token = (api_key or os.environ.get("TIINGO_API_KEY", "")).strip()
    if not token:
        raise MarketFetchNetworkError("TIINGO_API_KEY is not set for --source tiingo.")
    ordered = [strip_market_prefix(s) for s in symbols if s.strip()]
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not ordered:
        return FetchResult({}, [], {}, {}, fetched_at)

    universe: dict[str, pd.DataFrame] = {}
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    source_used: dict[str, str] = {}

    first = ordered[0]
    try:
        universe[first] = fetch_symbol_from_tiingo(
            first,
            api_key=token,
            start_date=start_date,
            end_date=end_date,
            lookback_days=lookback_days,
            timeout_sec=timeout_sec,
        )
        succeeded.append(first)
        source_used[first] = "tiingo_daily_v1"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        if exc.code in {401, 403}:
            raise MarketFetchNetworkError(f"Tiingo API auth failed (HTTP {exc.code}: {body}).") from exc
        failed[first] = f"HTTP {exc.code}: {body}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MarketFetchNetworkError(f"Tiingo API unreachable ({exc}).") from exc
    except Exception as exc:
        failed[first] = str(exc)

    remaining = ordered[1:]
    if remaining:
        workers = max(1, min(max_workers, len(remaining)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    fetch_symbol_from_tiingo,
                    sym,
                    api_key=token,
                    start_date=start_date,
                    end_date=end_date,
                    lookback_days=lookback_days,
                    timeout_sec=timeout_sec,
                ): sym
                for sym in remaining
            }
            for fut in as_completed(future_map):
                sym = future_map[fut]
                try:
                    universe[sym] = fut.result()
                    succeeded.append(sym)
                    source_used[sym] = "tiingo_daily_v1"
                except Exception as exc:
                    failed[sym] = str(exc)

    succeeded.sort()
    return FetchResult(universe, succeeded, failed, source_used, fetched_at)


def parse_polygon_aggs_json(payload: Mapping[str, Any], symbol: str) -> pd.DataFrame:
    """Parse Polygon.io `/v2/aggs/ticker/...` JSON into a validated Date-indexed OHLCV DataFrame."""
    status = str(payload.get("status", "")).upper()
    if status == "ERROR":
        raise ValueError(f"Polygon error for {symbol}: {payload.get('error') or payload.get('message')}")
    results = payload.get("results") or []
    if not results:
        raise ValueError(f"Polygon returned empty results for {symbol}")
    rows: list[dict[str, Any]] = []
    for item in results:
        try:
            ts_ms = int(item["t"])
            o_f = float(item["o"])
            h_f = float(item["h"])
            l_f = float(item["l"])
            c_f = float(item["c"])
            v_f = float(item.get("v", 0.0) or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o_f, h_f, l_f, c_f, v_f)):
            continue
        if min(o_f, h_f, l_f, c_f) <= 0 or v_f < 0:
            continue
        dt_str = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        rows.append(
            {
                "Date": dt_str,
                "Open": o_f,
                "High": max(h_f, o_f, c_f),
                "Low": min(l_f, o_f, c_f),
                "Close": c_f,
                "Volume": v_f,
            }
        )
    if not rows:
        raise ValueError(f"Polygon returned no valid OHLCV rows for {symbol}")
    frame = pd.DataFrame(rows)
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.normalize()
    frame = frame.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date")
    return frame


def fetch_symbol_from_polygon(
    symbol: str,
    *,
    api_key: str,
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 900,
    timeout_sec: float = 15.0,
) -> pd.DataFrame:
    """Fetch read-only Daily adjusted OHLCV for one US equity from Polygon.io REST API."""
    clean = strip_market_prefix(symbol)
    poly_sym = clean.replace("-", ".")
    end_dt = date.fromisoformat(end_date) if end_date else date.today()
    start_dt = (
        date.fromisoformat(start_date)
        if start_date
        else end_dt - timedelta(days=max(90, lookback_days))
    )
    query = urllib.parse.urlencode(
        {"adjusted": "true", "sort": "asc", "limit": 5000, "apiKey": api_key}
    )
    url = (
        f"https://api.polygon.io/v2/aggs/ticker/{urllib.parse.quote(poly_sym)}"
        f"/range/1/day/{start_dt.isoformat()}/{end_dt.isoformat()}?{query}"
    )
    payload = json.loads(_http_get_text(url, timeout_sec=timeout_sec, headers={"Accept": "application/json"}))
    return parse_polygon_aggs_json(payload, clean)


def fetch_universe_from_polygon(
    symbols: Sequence[str],
    *,
    api_key: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 900,
    max_workers: int = 4,
    timeout_sec: float = 15.0,
) -> FetchResult:
    """Concurrently fetch read-only Daily OHLCV across US equities using Polygon.io."""
    token = (api_key or os.environ.get("POLYGON_API_KEY", "")).strip()
    if not token:
        raise MarketFetchNetworkError("POLYGON_API_KEY is not set for --source polygon.")
    ordered = [strip_market_prefix(s) for s in symbols if s.strip()]
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not ordered:
        return FetchResult({}, [], {}, {}, fetched_at)

    universe: dict[str, pd.DataFrame] = {}
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    source_used: dict[str, str] = {}

    first = ordered[0]
    try:
        universe[first] = fetch_symbol_from_polygon(
            first,
            api_key=token,
            start_date=start_date,
            end_date=end_date,
            lookback_days=lookback_days,
            timeout_sec=timeout_sec,
        )
        succeeded.append(first)
        source_used[first] = "polygon_aggs_v2"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        if exc.code in {401, 403}:
            raise MarketFetchNetworkError(f"Polygon API auth failed (HTTP {exc.code}: {body}).") from exc
        failed[first] = f"HTTP {exc.code}: {body}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MarketFetchNetworkError(f"Polygon API unreachable ({exc}).") from exc
    except Exception as exc:
        failed[first] = str(exc)

    remaining = ordered[1:]
    if remaining:
        workers = max(1, min(max_workers, len(remaining)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    fetch_symbol_from_polygon,
                    sym,
                    api_key=token,
                    start_date=start_date,
                    end_date=end_date,
                    lookback_days=lookback_days,
                    timeout_sec=timeout_sec,
                ): sym
                for sym in remaining
            }
            for fut in as_completed(future_map):
                sym = future_map[fut]
                try:
                    universe[sym] = fut.result()
                    succeeded.append(sym)
                    source_used[sym] = "polygon_aggs_v2"
                except Exception as exc:
                    failed[sym] = str(exc)

    succeeded.sort()
    return FetchResult(universe, succeeded, failed, source_used, fetched_at)


def fetch_universe_daily_ohlcv(
    symbols: Sequence[str],
    *,
    source: str = "auto",
    lookback_range: str = "3y",
    lookback_days: int = 900,
    max_workers: int = 8,
    timeout_sec: float = 12.0,
    futu_host: str | None = None,
    futu_port: int | None = None,
    futu_access_token: str | None = None,
    futu_app_key: str | None = None,
    futu_private_key_path: str | Path | None = None,
    futu_webapi_url: str | None = None,
    tiingo_api_key: str | None = None,
    polygon_api_key: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    default_market: str = "US",
) -> FetchResult:
    """Fetch read-only Daily OHLCV across a symbol universe.

    In ``auto`` mode: tries Futu WebAPI -> Tiingo -> Polygon -> Futu OpenD -> Yahoo/Stooq.
    """
    ordered = [s.strip().upper() for s in symbols if s.strip()]
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not ordered:
        return FetchResult({}, [], {}, {}, fetched_at)

    if source == "futu_webapi":
        return fetch_universe_from_futu_webapi(
            ordered,
            access_token=futu_access_token,
            app_key=futu_app_key,
            private_key_path=futu_private_key_path,
            base_url=futu_webapi_url,
            start_date=start_date,
            end_date=end_date,
            lookback_days=lookback_days,
            default_market=default_market,
            max_workers=min(max_workers, 4),
            timeout_sec=timeout_sec,
        )

    if source == "tiingo":
        return fetch_universe_from_tiingo(
            ordered,
            api_key=tiingo_api_key,
            start_date=start_date,
            end_date=end_date,
            lookback_days=lookback_days,
            max_workers=min(max_workers, 6),
            timeout_sec=timeout_sec,
        )

    if source == "polygon":
        return fetch_universe_from_polygon(
            ordered,
            api_key=polygon_api_key,
            start_date=start_date,
            end_date=end_date,
            lookback_days=lookback_days,
            max_workers=min(max_workers, 4),
            timeout_sec=timeout_sec,
        )

    if source == "futu":
        return fetch_universe_from_futu(
            ordered,
            host=futu_host,
            port=futu_port,
            start_date=start_date,
            end_date=end_date,
            lookback_days=lookback_days,
            default_market=default_market,
        )

    futu_notes: list[str] = []
    if source == "auto":
        has_webapi_creds = bool(
            (futu_access_token or os.environ.get("FUTU_ACCESS_TOKEN", "")).strip()
            or (futu_app_key or os.environ.get("FUTU_APP_KEY", "")).strip()
            or (futu_private_key_path or os.environ.get("FUTU_PRIVATE_KEY_PATH", "")).strip()
            or Path(os.environ.get("FUTU_OAUTH_TOKEN_FILE") or DEFAULT_OAUTH_TOKEN_FILE).expanduser().is_file()
        )
        if has_webapi_creds:
            try:
                return fetch_universe_from_futu_webapi(
                    ordered,
                    access_token=futu_access_token,
                    app_key=futu_app_key,
                    private_key_path=futu_private_key_path,
                    base_url=futu_webapi_url,
                    start_date=start_date,
                    end_date=end_date,
                    lookback_days=lookback_days,
                    default_market=default_market,
                    max_workers=min(max_workers, 4),
                    timeout_sec=timeout_sec,
                )
            except MarketFetchNetworkError as exc:
                futu_notes.append(f"futu_webapi unavailable ({exc})")
        if (tiingo_api_key or os.environ.get("TIINGO_API_KEY", "")).strip():
            try:
                return fetch_universe_from_tiingo(
                    ordered,
                    api_key=tiingo_api_key,
                    start_date=start_date,
                    end_date=end_date,
                    lookback_days=lookback_days,
                    max_workers=min(max_workers, 6),
                    timeout_sec=timeout_sec,
                )
            except MarketFetchNetworkError as exc:
                futu_notes.append(f"tiingo unavailable ({exc})")
        if (polygon_api_key or os.environ.get("POLYGON_API_KEY", "")).strip():
            try:
                return fetch_universe_from_polygon(
                    ordered,
                    api_key=polygon_api_key,
                    start_date=start_date,
                    end_date=end_date,
                    lookback_days=lookback_days,
                    max_workers=min(max_workers, 4),
                    timeout_sec=timeout_sec,
                )
            except MarketFetchNetworkError as exc:
                futu_notes.append(f"polygon unavailable ({exc})")
        try:
            return fetch_universe_from_futu(
                ordered,
                host=futu_host,
                port=futu_port,
                start_date=start_date,
                end_date=end_date,
                lookback_days=lookback_days,
                default_market=default_market,
            )
        except MarketFetchNetworkError as exc:
            futu_notes.append(f"futu_opend unavailable ({exc})")
    futu_note = ("; ".join(futu_notes) + "; ") if futu_notes else ""

    universe: dict[str, pd.DataFrame] = {}
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    source_used: dict[str, str] = {}

    first = ordered[0]
    try:
        df0, prov0 = fetch_symbol_daily_ohlcv(
            first, source=source, lookback_range=lookback_range, timeout_sec=timeout_sec
        )
        universe[strip_market_prefix(first)] = df0
        succeeded.append(strip_market_prefix(first))
        source_used[strip_market_prefix(first)] = prov0
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MarketFetchNetworkError(
            f"{futu_note}Outbound public market data fetch is unreachable ({exc}). "
            "Start Futu OpenD (`--source futu`) or use the TradingView browser fallback."
        ) from exc
    except Exception as exc:
        failed[strip_market_prefix(first)] = f"{futu_note}{exc}"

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
                sym = strip_market_prefix(future_map[fut])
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
    combined = (
        pd.concat(frames, axis=0, ignore_index=True)
        if frames
        else pd.DataFrame(columns=["Symbol", "Date", "Open", "High", "Low", "Close", "Volume"])
    )
    combined.to_csv(dest, index=False)
    return dest


def parse_nasdaq_earnings_json(
    payload: Mapping[str, Any],
    target_date: str,
) -> dict[str, str]:
    """Parse Nasdaq public earnings calendar JSON for one date -> {SYMBOL: YYYY-MM-DD}."""
    data = payload.get("data") or {}
    rows = data.get("rows") or []
    result: dict[str, str] = {}
    clean_date = date.fromisoformat(target_date).isoformat()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("symbol", "")).strip().upper()
        if sym and sym.replace(".", "").replace("-", "").isalnum():
            result[sym] = clean_date
    return result


def fetch_nasdaq_earnings_calendar(
    start_date: str | None = None,
    *,
    days: int = 7,
    timeout_sec: float = 10.0,
) -> dict[str, str]:
    """Fetch read-only upcoming US earnings dates from Nasdaq's public calendar JSON.

    Gracefully returns an empty dict if the endpoint is unreachable or blocked in offline sandboxes.
    """
    base_dt = date.fromisoformat(start_date) if start_date else date.today()
    earnings_map: dict[str, str] = {}
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/",
    }
    for offset in range(max(1, days)):
        dt = base_dt + timedelta(days=offset)
        if dt.weekday() >= 5:
            continue
        dt_str = dt.isoformat()
        url = f"https://api.nasdaq.com/api/calendar/earnings?date={dt_str}"
        try:
            raw = _http_get_text(url, timeout_sec=timeout_sec, headers=headers)
            day_map = parse_nasdaq_earnings_json(json.loads(raw), dt_str)
            for sym, earn_dt in day_map.items():
                # Keep the earliest upcoming earnings date per symbol.
                if sym not in earnings_map:
                    earnings_map[sym] = earn_dt
        except Exception:
            # Never break offline or network-restricted runs.
            continue
    return earnings_map
