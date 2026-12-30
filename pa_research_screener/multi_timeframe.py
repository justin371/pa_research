"""Strictly causal Weekly + Daily multi-timeframe context and alignment engine.

Resamples Daily OHLCV bars strictly <= as_of_date into ISO trading weeks so mid-week
cutoffs never peek at later days in the same calendar week. Weekly context enriches
Daily screening and visual review without overriding the Daily primary pattern label.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

import numpy as np
import pandas as pd

from pa_research_screener.data_loader import slice_as_of
from pa_research_screener.features import (
    classify_ema_slope,
    classify_market_cycle,
    compute_atr,
    compute_ema,
    compute_overlap_ratio,
    detect_causal_swings,
)


@dataclass(frozen=True)
class WeeklyContext:
    """Strictly causal Weekly higher-timeframe summary computed <= as_of_date."""

    as_of_date: str
    week_end_date: str
    is_partial_week: bool
    weekly_bar_count: int
    weekly_close: float
    weekly_ema20: float
    weekly_ema50: float | None
    weekly_ema20_slope: str
    weekly_ema50_slope: str
    weekly_market_cycle: str
    weekly_bias: str  # "bullish" | "bearish" | "neutral" | "unknown"
    weekly_tr_position_26w: float
    weekly_key_high_26w: float
    weekly_key_low_26w: float
    weekly_above_ema20: bool
    weekly_resistance_distance_atr: float | None = None
    weekly_support_distance_atr: float | None = None
    weekly_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WeeklyContext":
        return cls(
            as_of_date=str(data["as_of_date"]),
            week_end_date=str(data["week_end_date"]),
            is_partial_week=bool(data.get("is_partial_week", False)),
            weekly_bar_count=int(data["weekly_bar_count"]),
            weekly_close=float(data["weekly_close"]),
            weekly_ema20=float(data["weekly_ema20"]),
            weekly_ema50=(
                float(data["weekly_ema50"])
                if data.get("weekly_ema50") not in (None, "")
                else None
            ),
            weekly_ema20_slope=str(data.get("weekly_ema20_slope", "unknown")),
            weekly_ema50_slope=str(data.get("weekly_ema50_slope", "unknown")),
            weekly_market_cycle=str(data.get("weekly_market_cycle", "unknown")),
            weekly_bias=str(data.get("weekly_bias", "unknown")),
            weekly_tr_position_26w=float(data.get("weekly_tr_position_26w", 0.5)),
            weekly_key_high_26w=float(data["weekly_key_high_26w"]),
            weekly_key_low_26w=float(data["weekly_key_low_26w"]),
            weekly_above_ema20=bool(data.get("weekly_above_ema20", False)),
            weekly_resistance_distance_atr=(
                float(data["weekly_resistance_distance_atr"])
                if data.get("weekly_resistance_distance_atr") not in (None, "")
                else None
            ),
            weekly_support_distance_atr=(
                float(data["weekly_support_distance_atr"])
                if data.get("weekly_support_distance_atr") not in (None, "")
                else None
            ),
            weekly_notes=list(data.get("weekly_notes", [])),
        )


def resample_daily_to_weekly_causal(
    full_bars: pd.DataFrame,
    as_of_date: str | pd.Timestamp,
) -> tuple[pd.DataFrame, bool]:
    """Aggregate Daily OHLCV strictly <= as_of_date into ISO trading-week bars.

    Returns ``(weekly_df, is_partial_week)``. The final weekly bar is labeled with
    the last actual completed Daily date inside that week (never a future Friday).
    """
    daily = slice_as_of(full_bars, as_of_date)
    if daily.empty:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"]), False

    iso = daily.index.isocalendar()
    week_codes = iso["year"].to_numpy(dtype=np.int64) * 100 + iso["week"].to_numpy(dtype=np.int64)
    # Identify contiguous ISO week boundaries in O(N) numpy instead of Python groupby loops.
    change_idx = np.flatnonzero(np.concatenate(([True], week_codes[1:] != week_codes[:-1], [True])))
    opens = daily["Open"].to_numpy(dtype=float)
    highs = daily["High"].to_numpy(dtype=float)
    lows = daily["Low"].to_numpy(dtype=float)
    closes = daily["Close"].to_numpy(dtype=float)
    vols = daily["Volume"].to_numpy(dtype=float)
    dates = daily.index

    w_dates = [dates[end - 1] for end in change_idx[1:]]
    w_open = [float(opens[s]) for s in change_idx[:-1]]
    w_high = [float(np.max(highs[s:e])) for s, e in zip(change_idx[:-1], change_idx[1:])]
    w_low = [float(np.min(lows[s:e])) for s, e in zip(change_idx[:-1], change_idx[1:])]
    w_close = [float(closes[e - 1]) for e in change_idx[1:]]
    w_vol = [float(np.sum(vols[s:e])) for s, e in zip(change_idx[:-1], change_idx[1:])]

    weekly = pd.DataFrame(
        {"Open": w_open, "High": w_high, "Low": w_low, "Close": w_close, "Volume": w_vol},
        index=pd.DatetimeIndex(w_dates, name="Date"),
    )
    last_ts = pd.Timestamp(dates[-1])
    is_partial = last_ts.weekday() < 4
    return weekly, is_partial


def analyze_weekly_context(
    full_bars: pd.DataFrame,
    as_of_date: str | pd.Timestamp,
    *,
    daily_atr14: float | None = None,
) -> WeeklyContext | None:
    """Compute strictly causal Weekly market cycle, EMA slopes, and key levels <= as_of_date."""
    weekly, is_partial = resample_daily_to_weekly_causal(full_bars, as_of_date)
    if len(weekly) < 12:
        return None

    w_closes = weekly["Close"].to_numpy(dtype=float)
    w_ema20 = compute_ema(w_closes, 20)
    w_ema50 = compute_ema(w_closes, 50) if len(weekly) >= 30 else None
    w_atr14 = compute_atr(weekly, min(14, len(weekly)))
    latest_w_atr = float(w_atr14[-1]) if w_atr14.size else 0.0

    w_s20 = classify_ema_slope(w_ema20, latest_w_atr, lookback=4, min_bars=min(12, len(weekly)))
    w_s50 = (
        classify_ema_slope(w_ema50, latest_w_atr, lookback=4, min_bars=min(30, len(weekly)))
        if w_ema50 is not None
        else "unknown"
    )
    w_overlap = compute_overlap_ratio(weekly, min(16, len(weekly) - 1))
    w_cycle = classify_market_cycle(
        weekly,
        ema20=w_ema20,
        ema50=w_ema50 if w_ema50 is not None else w_ema20,
        ema20_slope=w_s20,
        ema50_slope=w_s50 if w_s50 != "unknown" else w_s20,
        overlap_ratio_20=w_overlap,
        atr14=latest_w_atr,
    )

    latest_c = float(w_closes[-1])
    latest_e20 = float(w_ema20[-1])
    latest_e50 = float(w_ema50[-1]) if w_ema50 is not None else None
    above_e20 = latest_c >= latest_e20

    if w_cycle in {"strong_bull_trend", "broad_bull_channel"} or (
        w_s20 == "up" and latest_c > latest_e20 and (latest_e50 is None or latest_c >= latest_e50)
    ):
        bias = "bullish"
    elif w_cycle in {"strong_bear_trend", "broad_bear_channel"} or (
        w_s20 == "down" and latest_c < latest_e20 and (latest_e50 is None or latest_c <= latest_e50)
    ):
        bias = "bearish"
    else:
        bias = "neutral"

    tail_26 = weekly.iloc[-min(26, len(weekly)) :]
    hi_26 = float(tail_26["High"].max())
    lo_26 = float(tail_26["Low"].min())
    span_26 = hi_26 - lo_26
    pos_26 = float((latest_c - lo_26) / span_26) if span_26 > 1e-12 else 0.5

    # Causal Weekly swing highs/lows for higher-timeframe obstacle awareness.
    w_swings = detect_causal_swings(weekly, left=2, right=2)
    res_candidates = [hi_26] + [p.price for p in w_swings if p.kind == "high" and p.price > latest_c]
    sup_candidates = [lo_26] + [p.price for p in w_swings if p.kind == "low" and p.price < latest_c]
    nearest_res = min((p for p in res_candidates if p > latest_c), default=None)
    nearest_sup = max((p for p in sup_candidates if p < latest_c), default=None)

    denom_atr = daily_atr14 if (daily_atr14 and daily_atr14 > 0) else (latest_w_atr / 2.2 if latest_w_atr > 0 else 0.0)
    res_dist = round((nearest_res - latest_c) / denom_atr, 2) if (nearest_res is not None and denom_atr > 0) else None
    sup_dist = round((latest_c - nearest_sup) / denom_atr, 2) if (nearest_sup is not None and denom_atr > 0) else None

    notes: list[str] = []
    if is_partial:
        notes.append("partial_current_week_bar")
    if pos_26 >= 0.92 and w_cycle == "trading_range":
        notes.append("near_weekly_range_top")
    if pos_26 <= 0.08 and w_cycle == "trading_range":
        notes.append("near_weekly_range_bottom")
    if latest_w_atr > 0 and abs(latest_c - latest_e20) >= 2.5 * latest_w_atr:
        notes.append("weekly_extended_from_ema20")

    return WeeklyContext(
        as_of_date=pd.Timestamp(as_of_date).strftime("%Y-%m-%d"),
        week_end_date=pd.Timestamp(weekly.index[-1]).strftime("%Y-%m-%d"),
        is_partial_week=is_partial,
        weekly_bar_count=len(weekly),
        weekly_close=round(latest_c, 4),
        weekly_ema20=round(latest_e20, 4),
        weekly_ema50=round(latest_e50, 4) if latest_e50 is not None else None,
        weekly_ema20_slope=w_s20,
        weekly_ema50_slope=w_s50,
        weekly_market_cycle=w_cycle,
        weekly_bias=bias,
        weekly_tr_position_26w=round(pos_26, 4),
        weekly_key_high_26w=round(hi_26, 4),
        weekly_key_low_26w=round(lo_26, 4),
        weekly_above_ema20=above_e20,
        weekly_resistance_distance_atr=res_dist,
        weekly_support_distance_atr=sup_dist,
        weekly_notes=notes,
    )


def evaluate_mtf_alignment(
    weekly_ctx: WeeklyContext | None,
    daily_direction: str,
) -> tuple[str, float]:
    """Evaluate Weekly-vs-Daily directional alignment and return (label, prefilter_score_delta)."""
    if weekly_ctx is None:
        return "unknown", 0.0
    direction = daily_direction.strip().lower()
    if direction not in {"long", "short"} or weekly_ctx.weekly_bias == "unknown":
        return "unknown", 0.0
    if weekly_ctx.weekly_bias == "neutral":
        return "neutral", 0.0
    if (direction == "long" and weekly_ctx.weekly_bias == "bullish") or (
        direction == "short" and weekly_ctx.weekly_bias == "bearish"
    ):
        # Penalize slightly if Weekly is right against a trading-range edge obstacle.
        if direction == "long" and "near_weekly_range_top" in weekly_ctx.weekly_notes:
            return "aligned_near_htf_obstacle", 0.01
        if direction == "short" and "near_weekly_range_bottom" in weekly_ctx.weekly_notes:
            return "aligned_near_htf_obstacle", 0.01
        return "aligned", 0.05
    return "counter", -0.04
