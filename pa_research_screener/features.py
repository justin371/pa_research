"""Strictly causal Al Brooks quantitative feature extraction on Daily OHLCV."""

from __future__ import annotations

import math
from typing import Sequence

import numpy as np
import pandas as pd

from pa_research_screener.models import StructuralLevel, SwingPivot


def compute_ema(values: Sequence[float] | np.ndarray, period: int) -> np.ndarray:
    """Compute standard exponential moving average matching render_pa_blind_daily_batch."""
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return np.array([], dtype=float)
    alpha = 2.0 / (period + 1.0)
    out = np.empty_like(arr, dtype=float)
    out[0] = arr[0]
    for i in range(1, arr.size):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def compute_atr(df: pd.DataFrame, period: int = 14) -> np.ndarray:
    """Compute causal Average True Range over completed bars."""
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    n = len(df)
    if n == 0:
        return np.array([], dtype=float)
    tr = np.empty(n, dtype=float)
    tr[0] = highs[0] - lows[0]
    if n > 1:
        prev_close = closes[:-1]
        tr[1:] = np.maximum.reduce(
            [
                highs[1:] - lows[1:],
                np.abs(highs[1:] - prev_close),
                np.abs(lows[1:] - prev_close),
            ]
        )
    out = np.empty(n, dtype=float)
    window = max(1, period)
    for i in range(n):
        start = max(0, i - window + 1)
        out[i] = float(np.mean(tr[start : i + 1]))
    return out


def classify_ema_slope(
    ema_values: np.ndarray,
    atr_latest: float,
    *,
    lookback: int = 5,
    min_bars: int = 20,
    slope_atr_threshold: float = 0.035,
) -> str:
    """Classify EMA slope as up / down / flat / unknown using causal lookback."""
    if ema_values.size < max(min_bars, lookback + 1) or not math.isfinite(atr_latest) or atr_latest <= 0:
        return "unknown"
    delta = float(ema_values[-1] - ema_values[-1 - lookback])
    per_bar_atr = delta / (atr_latest * lookback)
    recent_step = float(ema_values[-1] - ema_values[-2])
    if per_bar_atr >= slope_atr_threshold and recent_step >= -0.01 * atr_latest:
        return "up"
    if per_bar_atr <= -slope_atr_threshold and recent_step <= 0.01 * atr_latest:
        return "down"
    return "flat"


def compute_overlap_ratio(df: pd.DataFrame, window: int = 20) -> float:
    """Compute average bar-to-bar range overlap over the last `window` completed bars."""
    tail = df.iloc[-max(2, window + 1) :]
    if len(tail) < 2:
        return 0.0
    highs = tail["High"].to_numpy(dtype=float)
    lows = tail["Low"].to_numpy(dtype=float)
    ratios: list[float] = []
    for i in range(1, len(tail)):
        rng = highs[i] - lows[i]
        if rng <= 1e-12:
            ratios.append(1.0)
            continue
        overlap = max(0.0, min(highs[i], highs[i - 1]) - max(lows[i], lows[i - 1]))
        ratios.append(min(1.0, overlap / rng))
    return float(np.mean(ratios)) if ratios else 0.0


def compute_body_ratio(df: pd.DataFrame, window: int = 10) -> float:
    """Compute average |Close - Open| / (High - Low) over recent bars."""
    tail = df.iloc[-max(1, window) :]
    if tail.empty:
        return 0.0
    ranges = (tail["High"] - tail["Low"]).to_numpy(dtype=float)
    bodies = np.abs((tail["Close"] - tail["Open"]).to_numpy(dtype=float))
    valid = ranges > 1e-12
    if not np.any(valid):
        return 0.0
    return float(np.mean(bodies[valid] / ranges[valid]))


def detect_causal_swings(
    df: pd.DataFrame,
    *,
    left: int = 3,
    right: int = 3,
) -> list[SwingPivot]:
    """Detect swing highs/lows that are strictly confirmed on or before the last bar.

    A pivot at bar ``i`` is only included if ``i + right < len(df)`` so future bars
    beyond the cutoff are never referenced.
    """
    n = len(df)
    if n < left + right + 1:
        return []
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    dates = df.index

    pivots: list[SwingPivot] = []
    for i in range(left, n - right):
        win_h = highs[i - left : i + right + 1]
        win_l = lows[i - left : i + right + 1]
        date_str = pd.Timestamp(dates[i]).strftime("%Y-%m-%d")
        if highs[i] >= np.max(win_h) and highs[i] > np.max(highs[i - left : i]):
            pivots.append(
                SwingPivot(
                    bar_index=i,
                    date=date_str,
                    price=float(highs[i]),
                    kind="high",
                    strength=right,
                    confirmed_bar_index=i + right,
                )
            )
        if lows[i] <= np.min(win_l) and lows[i] < np.min(lows[i - left : i]):
            pivots.append(
                SwingPivot(
                    bar_index=i,
                    date=date_str,
                    price=float(lows[i]),
                    kind="low",
                    strength=right,
                    confirmed_bar_index=i + right,
                )
            )
    return pivots


def detect_open_gaps(df: pd.DataFrame, lookback: int = 120) -> list[StructuralLevel]:
    """Find unfilled daily price gaps within the recent causal window."""
    n = len(df)
    if n < 2:
        return []
    start = max(1, n - lookback)
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    latest_close = float(df["Close"].iloc[-1])
    atr = float(compute_atr(df, 14)[-1]) or 1.0
    levels: list[StructuralLevel] = []

    for i in range(start, n):
        # Bullish gap up: Low[i] > High[i-1], still open if subsequent min(Low) > High[i-1]
        if lows[i] > highs[i - 1]:
            subsequent_low = float(np.min(lows[i:]))
            if subsequent_low > highs[i - 1]:
                gap_price = float(highs[i - 1])
                dt = pd.Timestamp(df.index[i]).strftime("%Y-%m-%d")
                levels.append(
                    StructuralLevel(
                        price=gap_price,
                        kind="open_gap_support",
                        source_date=dt,
                        distance_atr=round((gap_price - latest_close) / atr, 3),
                        label=f"open_gap_up_{dt}",
                    )
                )
        # Bearish gap down: High[i] < Low[i-1], still open if subsequent max(High) < Low[i-1]
        if highs[i] < lows[i - 1]:
            subsequent_high = float(np.max(highs[i:]))
            if subsequent_high < lows[i - 1]:
                gap_price = float(lows[i - 1])
                dt = pd.Timestamp(df.index[i]).strftime("%Y-%m-%d")
                levels.append(
                    StructuralLevel(
                        price=gap_price,
                        kind="open_gap_resistance",
                        source_date=dt,
                        distance_atr=round((gap_price - latest_close) / atr, 3),
                        label=f"open_gap_down_{dt}",
                    )
                )
    return levels[-6:]


def extract_structural_levels(
    df: pd.DataFrame,
    major_swings: Sequence[SwingPivot],
    *,
    ema20: float,
    ema50: float,
    ema200: float | None,
    atr14: float,
) -> list[StructuralLevel]:
    """Assemble deduplicated causal S/R, TR bounds, gaps, and EMA levels."""
    if df.empty:
        return []
    latest_close = float(df["Close"].iloc[-1])
    latest_date = pd.Timestamp(df.index[-1]).strftime("%Y-%m-%d")
    atr = atr14 if atr14 > 0 else max(latest_close * 0.01, 1e-6)
    levels: list[StructuralLevel] = []

    for pivot in major_swings[-16:]:
        kind = "major_swing_high" if pivot.kind == "high" else "major_swing_low"
        levels.append(
            StructuralLevel(
                price=pivot.price,
                kind=kind,
                source_date=pivot.date,
                distance_atr=round((pivot.price - latest_close) / atr, 3),
                label=f"{kind}_{pivot.date}",
            )
        )

    for window in (60, 120):
        tail = df.iloc[-min(len(df), window) :]
        hi_idx = tail["High"].idxmax()
        lo_idx = tail["Low"].idxmin()
        hi_price = float(tail["High"].max())
        lo_price = float(tail["Low"].min())
        levels.append(
            StructuralLevel(
                price=hi_price,
                kind=f"tr_high_{window}",
                source_date=pd.Timestamp(hi_idx).strftime("%Y-%m-%d"),
                distance_atr=round((hi_price - latest_close) / atr, 3),
                label=f"{window}d_high_{pd.Timestamp(hi_idx).strftime('%Y-%m-%d')}",
            )
        )
        levels.append(
            StructuralLevel(
                price=lo_price,
                kind=f"tr_low_{window}",
                source_date=pd.Timestamp(lo_idx).strftime("%Y-%m-%d"),
                distance_atr=round((lo_price - latest_close) / atr, 3),
                label=f"{window}d_low_{pd.Timestamp(lo_idx).strftime('%Y-%m-%d')}",
            )
        )

    levels.extend(detect_open_gaps(df, lookback=120))

    for name, val in (("ema20", ema20), ("ema50", ema50), ("ema200", ema200)):
        if val is not None and math.isfinite(val):
            levels.append(
                StructuralLevel(
                    price=float(val),
                    kind=name,
                    source_date=latest_date,
                    distance_atr=round((float(val) - latest_close) / atr, 3),
                    label=f"daily_{name}",
                )
            )

    # Sort by proximity to latest close for compact reporting.
    levels.sort(key=lambda lvl: abs(lvl.distance_atr))
    return levels


def classify_market_cycle(
    df: pd.DataFrame,
    *,
    ema20: np.ndarray,
    ema50: np.ndarray,
    ema20_slope: str,
    ema50_slope: str,
    overlap_ratio_20: float,
    atr14: float,
) -> str:
    """Estimate coarse Al Brooks market cycle from causal Daily price action."""
    n = len(df)
    if n < 20 or atr14 <= 0:
        return "unknown"

    recent_20 = df.iloc[-20:]
    closes_20 = recent_20["Close"].to_numpy(dtype=float)
    ema20_tail = ema20[-20:]
    above_ema20_frac = float(np.mean(closes_20 > ema20_tail))
    below_ema20_frac = float(np.mean(closes_20 < ema20_tail))

    # Check exhaustion / climax: extreme extension away from EMA20 or wide-range spike bar.
    latest_close = float(df["Close"].iloc[-1])
    latest_range = float(df["High"].iloc[-1] - df["Low"].iloc[-1])
    dist_ema20_atr = abs(latest_close - float(ema20[-1])) / atr14
    if dist_ema20_atr >= 3.5 or latest_range >= 3.0 * atr14:
        return "transition_or_climax"

    # Strong trend (Breakout / Tight Channel): aligned EMAs, persistent side of EMA20, lower overlap.
    if (
        ema20_slope == "up"
        and ema50_slope == "up"
        and ema20[-1] > ema50[-1]
        and above_ema20_frac >= 0.75
        and overlap_ratio_20 < 0.58
    ):
        return "strong_bull_trend"
    if (
        ema20_slope == "down"
        and ema50_slope == "down"
        and ema20[-1] < ema50[-1]
        and below_ema20_frac >= 0.75
        and overlap_ratio_20 < 0.58
    ):
        return "strong_bear_trend"

    # Broad channel: directional EMA20/50 but higher overlap / frequent two-sided pullbacks.
    if ema20_slope == "up" and ema50_slope in {"up", "flat"} and above_ema20_frac >= 0.55:
        return "broad_bull_channel"
    if ema20_slope == "down" and ema50_slope in {"down", "flat"} and below_ema20_frac >= 0.55:
        return "broad_bear_channel"

    # High overlap or mixed/flat EMAs -> trading range.
    if overlap_ratio_20 >= 0.55 or (ema20_slope == "flat" and ema50_slope == "flat"):
        return "trading_range"

    return "transition_or_climax"
