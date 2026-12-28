"""Extensible Al Brooks pattern specification registry and Phase 1 coarse detectors."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np
import pandas as pd

from pa_research_screener.models import PatternHint, SwingPivot


@dataclass(frozen=True)
class FeatureContext:
    """Causal precomputed arrays passed to pattern hint detectors."""

    symbol: str
    as_of_date: str
    ema20: np.ndarray
    ema50: np.ndarray
    ema200: np.ndarray | None
    ema20_slope: str
    ema50_slope: str
    atr14: np.ndarray
    overlap_ratio_20: float
    tr_high_60: float
    tr_low_60: float
    tr_position_60: float
    market_cycle_hint: str
    minor_swings: Sequence[SwingPivot]
    major_swings: Sequence[SwingPivot]


DetectorFn = Callable[[pd.DataFrame, FeatureContext], list[PatternHint]]


@dataclass(frozen=True)
class PatternSpec:
    """Declarative specification for one PA pattern family."""

    code: str
    name_zh: str
    doc_path: str
    phase: int
    brooks_query_terms: tuple[str, ...]
    vision_checklist: tuple[str, ...]
    detector: DetectorFn | None = None


def _bar_body_ratio(row_open: float, row_high: float, row_low: float, row_close: float) -> float:
    rng = row_high - row_low
    if rng <= 1e-12:
        return 0.0
    return abs(row_close - row_open) / rng


def _count_bull_pullback_attempts(df: pd.DataFrame, start_idx: int, end_idx: int) -> int:
    """Count Brooks H1/H2/H3 resumption attempts inside a bullish pullback slice."""
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    opens = df["Open"].to_numpy(dtype=float)

    attempts = 0
    in_pullback_leg = False
    for idx in range(max(1, start_idx), min(len(df), end_idx + 1)):
        made_lower_low = lows[idx] < lows[idx - 1]
        bear_bar = closes[idx] < opens[idx]
        if made_lower_low or bear_bar:
            in_pullback_leg = True
        if in_pullback_leg and (highs[idx] > highs[idx - 1] or (idx == end_idx and closes[idx] > opens[idx])):
            attempts += 1
            in_pullback_leg = False
    return attempts


def _count_bear_pullback_attempts(df: pd.DataFrame, start_idx: int, end_idx: int) -> int:
    """Count Brooks L1/L2/L3 resumption attempts inside a bearish rally/pullback slice."""
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    opens = df["Open"].to_numpy(dtype=float)

    attempts = 0
    in_pullback_leg = False
    for idx in range(max(1, start_idx), min(len(df), end_idx + 1)):
        made_higher_high = highs[idx] > highs[idx - 1]
        bull_bar = closes[idx] > opens[idx]
        if made_higher_high or bull_bar:
            in_pullback_leg = True
        if in_pullback_leg and (lows[idx] < lows[idx - 1] or (idx == end_idx and closes[idx] < opens[idx])):
            attempts += 1
            in_pullback_leg = False
    return attempts


def _detect_abc_cont(df: pd.DataFrame, ctx: FeatureContext) -> list[PatternHint]:
    """Coarse detector for ABC Trend Continuation with H1/H2/L1/L2 attempt count."""
    n = len(df)
    if n < 30:
        return []
    atr = float(ctx.atr14[-1])
    if atr <= 0:
        return []

    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    opens = df["Open"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    dates = df.index
    last = n - 1
    hints: list[PatternHint] = []

    # --- Long ABC + H1/H2 ---
    # Look for a recent A-leg peak 2..16 bars ago and origin 4..18 bars prior to peak.
    search_start = max(10, last - 16)
    search_end = max(search_start + 1, last - 1)
    peak_idx = int(search_start + np.argmax(highs[search_start:search_end]))
    a_start_bound = max(0, peak_idx - 15)
    origin_idx = int(a_start_bound + np.argmin(lows[a_start_bound:peak_idx])) if peak_idx > a_start_bound else 0

    a_move = float(highs[peak_idx] - lows[origin_idx])
    pb_len = last - peak_idx
    if a_move >= 1.8 * atr and 2 <= pb_len <= 16:
        pb_low = float(np.min(lows[peak_idx + 1 : last + 1]))
        retrace = (float(highs[peak_idx]) - pb_low) / a_move
        # Pullback must stay meaningfully above A origin and not already broken far above peak.
        if 0.15 <= retrace <= 0.78 and closes[last] <= highs[peak_idx] + 0.35 * atr:
            a_slice = df.iloc[origin_idx : peak_idx + 1]
            bull_bars = int(np.sum(a_slice["Close"].to_numpy(dtype=float) > a_slice["Open"].to_numpy(dtype=float)))
            a_body = float(
                np.mean(
                    [
                        _bar_body_ratio(float(o), float(h), float(l), float(c))
                        for o, h, l, c in zip(
                            a_slice["Open"], a_slice["High"], a_slice["Low"], a_slice["Close"]
                        )
                    ]
                )
            )
            a_quality = "strong" if (a_move >= 2.8 * atr and bull_bars >= 3 and a_body >= 0.48) else "ordinary"

            pb_slice = df.iloc[peak_idx + 1 : last + 1]
            pb_bear_big = int(
                np.sum(
                    (pb_slice["Open"].to_numpy(dtype=float) - pb_slice["Close"].to_numpy(dtype=float))
                    > 0.9 * atr
                )
            )
            last_stabilizing = (
                closes[last] >= opens[last]
                or (closes[last] - lows[last]) / max(highs[last] - lows[last], 1e-9) >= 0.45
            )
            if retrace <= 0.55 and pb_bear_big <= 1:
                b_class = "controlled"
            elif retrace <= 0.78 and last_stabilizing:
                b_class = "deep_but_late_controlled"
            else:
                b_class = "uncontrolled"

            if b_class != "uncontrolled" and last_stabilizing:
                attempts = _count_bull_pullback_attempts(df, peak_idx + 1, last)
                if attempts <= 1:
                    internal = "H1"
                elif attempts == 2:
                    internal = "H2"
                else:
                    internal = "pending"

                ema_aligned = ctx.ema20_slope == "up" and ctx.ema50_slope == "up"
                near_ema20 = abs(pb_low - float(ctx.ema20[-1])) <= 1.25 * atr
                score = 0.52
                if a_quality == "strong":
                    score += 0.14
                if b_class == "controlled":
                    score += 0.10
                if ema_aligned:
                    score += 0.12
                if near_ema20:
                    score += 0.06
                if internal in {"H1", "H2"}:
                    score += 0.04
                origin_date = pd.Timestamp(dates[origin_idx]).strftime("%Y-%m-%d")
                peak_date = pd.Timestamp(dates[peak_idx]).strftime("%Y-%m-%d")
                hints.append(
                    PatternHint(
                        pattern="ABC_CONT",
                        internal_label=internal,
                        direction="long",
                        score=round(min(0.98, score), 3),
                        a_leg_quality=a_quality,
                        b_leg_class=b_class,
                        lineage_id=f"{ctx.symbol}:ABC_LONG:{origin_date}:{peak_date}",
                        signal_bar_offset=0,
                        stop_anchor_price=pb_low,
                        rationale=(
                            f"Bull A-leg {a_move / atr:.1f} ATR ({origin_date}->{peak_date}, {a_quality}), "
                            f"{pb_len}-bar pullback retrace {retrace:.0%} ({b_class}), "
                            f"count={internal}, EMA20/50={ctx.ema20_slope}/{ctx.ema50_slope}"
                        ),
                    )
                )

    # --- Short ABC + L1/L2 ---
    trough_idx = int(search_start + np.argmin(lows[search_start:search_end]))
    a_start_bound_s = max(0, trough_idx - 15)
    origin_idx_s = (
        int(a_start_bound_s + np.argmax(highs[a_start_bound_s:trough_idx]))
        if trough_idx > a_start_bound_s
        else 0
    )
    a_move_s = float(highs[origin_idx_s] - lows[trough_idx])
    pb_len_s = last - trough_idx
    if a_move_s >= 1.8 * atr and 2 <= pb_len_s <= 16:
        pb_high = float(np.max(highs[trough_idx + 1 : last + 1]))
        retrace_s = (pb_high - float(lows[trough_idx])) / a_move_s
        if 0.15 <= retrace_s <= 0.78 and closes[last] >= lows[trough_idx] - 0.35 * atr:
            a_slice = df.iloc[origin_idx_s : trough_idx + 1]
            bear_bars = int(np.sum(a_slice["Close"].to_numpy(dtype=float) < a_slice["Open"].to_numpy(dtype=float)))
            a_body = float(
                np.mean(
                    [
                        _bar_body_ratio(float(o), float(h), float(l), float(c))
                        for o, h, l, c in zip(
                            a_slice["Open"], a_slice["High"], a_slice["Low"], a_slice["Close"]
                        )
                    ]
                )
            )
            a_quality_s = "strong" if (a_move_s >= 2.8 * atr and bear_bars >= 3 and a_body >= 0.48) else "ordinary"

            pb_slice = df.iloc[trough_idx + 1 : last + 1]
            pb_bull_big = int(
                np.sum(
                    (pb_slice["Close"].to_numpy(dtype=float) - pb_slice["Open"].to_numpy(dtype=float))
                    > 0.9 * atr
                )
            )
            last_stabilizing_s = (
                closes[last] <= opens[last]
                or (highs[last] - closes[last]) / max(highs[last] - lows[last], 1e-9) >= 0.45
            )
            if retrace_s <= 0.55 and pb_bull_big <= 1:
                b_class_s = "controlled"
            elif retrace_s <= 0.78 and last_stabilizing_s:
                b_class_s = "deep_but_late_controlled"
            else:
                b_class_s = "uncontrolled"

            if b_class_s != "uncontrolled" and last_stabilizing_s:
                attempts_s = _count_bear_pullback_attempts(df, trough_idx + 1, last)
                if attempts_s <= 1:
                    internal_s = "L1"
                elif attempts_s == 2:
                    internal_s = "L2"
                else:
                    internal_s = "pending"

                ema_aligned_s = ctx.ema20_slope == "down" and ctx.ema50_slope == "down"
                near_ema20_s = abs(pb_high - float(ctx.ema20[-1])) <= 1.25 * atr
                score_s = 0.52
                if a_quality_s == "strong":
                    score_s += 0.14
                if b_class_s == "controlled":
                    score_s += 0.10
                if ema_aligned_s:
                    score_s += 0.12
                if near_ema20_s:
                    score_s += 0.06
                if internal_s in {"L1", "L2"}:
                    score_s += 0.04
                origin_date_s = pd.Timestamp(dates[origin_idx_s]).strftime("%Y-%m-%d")
                trough_date_s = pd.Timestamp(dates[trough_idx]).strftime("%Y-%m-%d")
                hints.append(
                    PatternHint(
                        pattern="ABC_CONT",
                        internal_label=internal_s,
                        direction="short",
                        score=round(min(0.98, score_s), 3),
                        a_leg_quality=a_quality_s,
                        b_leg_class=b_class_s,
                        lineage_id=f"{ctx.symbol}:ABC_SHORT:{origin_date_s}:{trough_date_s}",
                        signal_bar_offset=0,
                        stop_anchor_price=pb_high,
                        rationale=(
                            f"Bear A-leg {a_move_s / atr:.1f} ATR ({origin_date_s}->{trough_date_s}, {a_quality_s}), "
                            f"{pb_len_s}-bar pullback retrace {retrace_s:.0%} ({b_class_s}), "
                            f"count={internal_s}, EMA20/50={ctx.ema20_slope}/{ctx.ema50_slope}"
                        ),
                    )
                )

    return hints


def _detect_bop(df: pd.DataFrame, ctx: FeatureContext) -> list[PatternHint]:
    """Coarse detector for Breakout Pullback (BOP) after causal boundary acceptance."""
    n = len(df)
    if n < 40:
        return []
    atr = float(ctx.atr14[-1])
    if atr <= 0:
        return []

    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    opens = df["Open"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    dates = df.index
    last = n - 1
    hints: list[PatternHint] = []

    # Candidate prior resistance/support from causal major swings 15..200 bars ago.
    prior_highs = [
        p for p in ctx.major_swings if p.kind == "high" and 12 <= (last - p.bar_index) <= 220
    ]
    prior_lows = [
        p for p in ctx.major_swings if p.kind == "low" and 12 <= (last - p.bar_index) <= 220
    ]

    # --- Long BOP ---
    best_long: PatternHint | None = None
    for pivot in reversed(prior_highs[-8:]):
        boundary = pivot.price
        # Find strong close above boundary 2..15 bars ago with follow-through.
        bo_idx: int | None = None
        for idx in range(max(pivot.bar_index + 3, last - 15), last - 1):
            if (
                closes[idx] > boundary + 0.25 * atr
                and closes[idx] > opens[idx]
                and closes[idx - 1] <= boundary + 0.15 * atr
                and closes[idx + 1] >= boundary
            ):
                bo_idx = idx
                break
        if bo_idx is None:
            continue
        pb_low = float(np.min(lows[bo_idx + 1 : last + 1]))
        # Pullback approaches boundary and holds without collapsing deep below it.
        if (
            pb_low <= boundary + 1.0 * atr
            and pb_low >= boundary - 0.65 * atr
            and closes[last] >= boundary - 0.15 * atr
            and (closes[last] >= opens[last] or closes[last] > closes[last - 1])
        ):
            bo_date = pd.Timestamp(dates[bo_idx]).strftime("%Y-%m-%d")
            score = 0.66
            if closes[last] > boundary + 0.1 * atr and closes[last] > opens[last]:
                score += 0.12
            if ctx.ema20_slope == "up":
                score += 0.08
            if pb_low >= boundary - 0.2 * atr:
                score += 0.06
            hint = PatternHint(
                pattern="BOP",
                internal_label="none",
                direction="long",
                score=round(min(0.96, score), 3),
                a_leg_quality="strong" if (closes[bo_idx] - opens[bo_idx]) >= 0.8 * atr else "ordinary",
                b_leg_class="controlled" if pb_low >= boundary - 0.25 * atr else "deep_but_late_controlled",
                lineage_id=f"{ctx.symbol}:BOP_LONG:{pivot.date}:{bo_date}",
                signal_bar_offset=0,
                stop_anchor_price=min(pb_low, boundary - 0.2 * atr),
                rationale=(
                    f"Bull breakout above prior swing high {boundary:.2f} ({pivot.date}) on {bo_date}, "
                    f"pullback low {pb_low:.2f} holding boundary with close {closes[last]:.2f}"
                ),
            )
            if best_long is None or hint.score > best_long.score:
                best_long = hint
    if best_long is not None:
        hints.append(best_long)

    # --- Short BOP ---
    best_short: PatternHint | None = None
    for pivot in reversed(prior_lows[-8:]):
        boundary = pivot.price
        bo_idx_s: int | None = None
        for idx in range(max(pivot.bar_index + 3, last - 15), last - 1):
            if (
                closes[idx] < boundary - 0.25 * atr
                and closes[idx] < opens[idx]
                and closes[idx - 1] >= boundary - 0.15 * atr
                and closes[idx + 1] <= boundary
            ):
                bo_idx_s = idx
                break
        if bo_idx_s is None:
            continue
        pb_high = float(np.max(highs[bo_idx_s + 1 : last + 1]))
        if (
            pb_high >= boundary - 1.0 * atr
            and pb_high <= boundary + 0.65 * atr
            and closes[last] <= boundary + 0.15 * atr
            and (closes[last] <= opens[last] or closes[last] < closes[last - 1])
        ):
            bo_date_s = pd.Timestamp(dates[bo_idx_s]).strftime("%Y-%m-%d")
            score_s = 0.66
            if closes[last] < boundary - 0.1 * atr and closes[last] < opens[last]:
                score_s += 0.12
            if ctx.ema20_slope == "down":
                score_s += 0.08
            if pb_high <= boundary + 0.2 * atr:
                score_s += 0.06
            hint_s = PatternHint(
                pattern="BOP",
                internal_label="none",
                direction="short",
                score=round(min(0.96, score_s), 3),
                a_leg_quality="strong" if (opens[bo_idx_s] - closes[bo_idx_s]) >= 0.8 * atr else "ordinary",
                b_leg_class="controlled" if pb_high <= boundary + 0.25 * atr else "deep_but_late_controlled",
                lineage_id=f"{ctx.symbol}:BOP_SHORT:{pivot.date}:{bo_date_s}",
                signal_bar_offset=0,
                stop_anchor_price=max(pb_high, boundary + 0.2 * atr),
                rationale=(
                    f"Bear breakdown below prior swing low {boundary:.2f} ({pivot.date}) on {bo_date_s}, "
                    f"pullback high {pb_high:.2f} holding below boundary with close {closes[last]:.2f}"
                ),
            )
            if best_short is None or hint_s.score > best_short.score:
                best_short = hint_s
    if best_short is not None:
        hints.append(best_short)

    return hints


def _detect_three_push_and_range_edge(df: pd.DataFrame, ctx: FeatureContext) -> list[PatternHint]:
    """Coarse detector for Three-Push Wedge (H3/L3) and Range-Edge reversal setups."""
    n = len(df)
    if n < 45:
        return []
    atr = float(ctx.atr14[-1])
    if atr <= 0:
        return []

    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    opens = df["Open"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    last = n - 1
    bar_rng = max(float(highs[last] - lows[last]), 1e-9)
    hints: list[PatternHint] = []

    recent_highs = [p for p in ctx.minor_swings if p.kind == "high" and (last - p.bar_index) <= 70]
    recent_lows = [p for p in ctx.minor_swings if p.kind == "low" and (last - p.bar_index) <= 70]

    # --- Short Wedge Top (3 rising pushes) or Range-Edge Top ---
    bear_rejection = (
        closes[last] < opens[last]
        or (highs[last] - closes[last]) / bar_rng >= 0.45
    )
    if bear_rejection:
        # Check 3 ascending pushes (2 confirmed prior rising highs + current push near/above 2nd)
        if len(recent_highs) >= 2:
            p1, p2 = recent_highs[-2], recent_highs[-1]
            local_top = float(np.max(highs[max(0, last - 2) : last + 1]))
            if p2.price > p1.price and local_top >= p2.price - 0.15 * atr and (last - p2.bar_index) >= 3:
                push1 = p2.price - p1.price
                push2 = local_top - p2.price
                weakening = push2 <= push1 * 1.15
                score = 0.58 + (0.12 if weakening else 0.0) + (0.10 if ctx.tr_position_60 >= 0.80 else 0.0)
                hints.append(
                    PatternHint(
                        pattern="H3_L3",
                        internal_label="L3",
                        direction="short",
                        score=round(min(0.92, score), 3),
                        a_leg_quality="not_applicable",
                        b_leg_class="not_applicable",
                        lineage_id=f"{ctx.symbol}:WEDGE_TOP:{p1.date}:{ctx.as_of_date}",
                        signal_bar_offset=0,
                        stop_anchor_price=local_top,
                        rationale=(
                            f"3-push ascending structure ({p1.price:.2f} -> {p2.price:.2f} -> {local_top:.2f}), "
                            f"TR pos {ctx.tr_position_60:.0%}, bearish rejection bar at cutoff"
                        ),
                    )
                )
        # Mature trading range upper-edge reversal (2nd test)
        if ctx.market_cycle_hint == "trading_range" and ctx.tr_position_60 >= 0.82:
            local_top = float(np.max(highs[max(0, last - 2) : last + 1]))
            hints.append(
                PatternHint(
                    pattern="RANGE_EDGE",
                    internal_label="none",
                    direction="short",
                    score=0.66,
                    a_leg_quality="not_applicable",
                    b_leg_class="not_applicable",
                    lineage_id=f"{ctx.symbol}:TR_TOP:{ctx.as_of_date}",
                    signal_bar_offset=0,
                    stop_anchor_price=max(local_top, ctx.tr_high_60),
                    rationale=(
                        f"Upper edge of 60d trading range (pos={ctx.tr_position_60:.0%}, "
                        f"TR high={ctx.tr_high_60:.2f}) with bearish rejection"
                    ),
                )
            )

    # --- Long Wedge Bottom (3 falling pushes) or Range-Edge Bottom ---
    bull_rejection = (
        closes[last] > opens[last]
        or (closes[last] - lows[last]) / bar_rng >= 0.45
    )
    if bull_rejection:
        if len(recent_lows) >= 2:
            p1, p2 = recent_lows[-2], recent_lows[-1]
            local_bot = float(np.min(lows[max(0, last - 2) : last + 1]))
            if p2.price < p1.price and local_bot <= p2.price + 0.15 * atr and (last - p2.bar_index) >= 3:
                push1 = p1.price - p2.price
                push2 = p2.price - local_bot
                weakening = push2 <= push1 * 1.15
                score = 0.58 + (0.12 if weakening else 0.0) + (0.10 if ctx.tr_position_60 <= 0.20 else 0.0)
                hints.append(
                    PatternHint(
                        pattern="H3_L3",
                        internal_label="H3",
                        direction="long",
                        score=round(min(0.92, score), 3),
                        a_leg_quality="not_applicable",
                        b_leg_class="not_applicable",
                        lineage_id=f"{ctx.symbol}:WEDGE_BOT:{p1.date}:{ctx.as_of_date}",
                        signal_bar_offset=0,
                        stop_anchor_price=local_bot,
                        rationale=(
                            f"3-push descending structure ({p1.price:.2f} -> {p2.price:.2f} -> {local_bot:.2f}), "
                            f"TR pos {ctx.tr_position_60:.0%}, bullish rejection bar at cutoff"
                        ),
                    )
                )
        if ctx.market_cycle_hint == "trading_range" and ctx.tr_position_60 <= 0.18:
            local_bot = float(np.min(lows[max(0, last - 2) : last + 1]))
            hints.append(
                PatternHint(
                    pattern="RANGE_EDGE",
                    internal_label="none",
                    direction="long",
                    score=0.66,
                    a_leg_quality="not_applicable",
                    b_leg_class="not_applicable",
                    lineage_id=f"{ctx.symbol}:TR_BOT:{ctx.as_of_date}",
                    signal_bar_offset=0,
                    stop_anchor_price=min(local_bot, ctx.tr_low_60),
                    rationale=(
                        f"Lower edge of 60d trading range (pos={ctx.tr_position_60:.0%}, "
                        f"TR low={ctx.tr_low_60:.2f}) with bullish rejection"
                    ),
                )
            )

    return hints


def _detect_failed_breakout(df: pd.DataFrame, ctx: FeatureContext) -> list[PatternHint]:
    """Coarse detector for Failed Breakout back inside prior 60-bar range boundary."""
    n = len(df)
    if n < 65:
        return []
    atr = float(ctx.atr14[-1])
    if atr <= 0:
        return []

    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    opens = df["Open"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    last = n - 1
    prior_window_high = float(np.max(highs[max(0, last - 64) : last - 3]))
    prior_window_low = float(np.min(lows[max(0, last - 64) : last - 3]))
    recent_high = float(np.max(highs[last - 3 : last + 1]))
    recent_low = float(np.min(lows[last - 3 : last + 1]))
    hints: list[PatternHint] = []

    # Failed upside breakout -> short
    if (
        recent_high > prior_window_high + 0.15 * atr
        and closes[last] < prior_window_high
        and closes[last] < opens[last]
    ):
        hints.append(
            PatternHint(
                pattern="FAILED_BREAKOUT",
                internal_label="none",
                direction="short",
                score=0.70,
                a_leg_quality="not_applicable",
                b_leg_class="not_applicable",
                lineage_id=f"{ctx.symbol}:FB_SHORT:{ctx.as_of_date}",
                signal_bar_offset=0,
                stop_anchor_price=recent_high,
                rationale=(
                    f"Upside poke to {recent_high:.2f} above prior 60d high {prior_window_high:.2f} "
                    f"failed back inside range (close {closes[last]:.2f})"
                ),
            )
        )

    # Failed downside breakout -> long
    if (
        recent_low < prior_window_low - 0.15 * atr
        and closes[last] > prior_window_low
        and closes[last] > opens[last]
    ):
        hints.append(
            PatternHint(
                pattern="FAILED_BREAKOUT",
                internal_label="none",
                direction="long",
                score=0.70,
                a_leg_quality="not_applicable",
                b_leg_class="not_applicable",
                lineage_id=f"{ctx.symbol}:FB_LONG:{ctx.as_of_date}",
                signal_bar_offset=0,
                stop_anchor_price=recent_low,
                rationale=(
                    f"Downside poke to {recent_low:.2f} below prior 60d low {prior_window_low:.2f} "
                    f"failed back inside range (close {closes[last]:.2f})"
                ),
            )
        )

    return hints


PATTERN_SPECS: tuple[PatternSpec, ...] = (
    PatternSpec(
        code="ABC_CONT",
        name_zh="ABC 趋势延续（含 H1/H2/L1/L2）",
        doc_path="patterns/03_abc_continuation/README.md",
        phase=1,
        brooks_query_terms=("pullback", "breakout", "follow through"),
        vision_checklist=(
            "确认父级背景为开放趋势或清晰通道，而非成熟区间中部摆动",
            "评估 A 腿推进质量（强 A 优先看 H1/L1，普通 A 优先等 H2/L2）",
            "评估 B 腿控制权变化（受控 vs 深但后段受控 vs 失控）与 EMA20/50 同向斜率",
            "确认 C 腿/信号 K 已出现方向恢复，且到最近第一独立障碍有 >= 1R 空间",
        ),
        detector=_detect_abc_cont,
    ),
    PatternSpec(
        code="BOP",
        name_zh="突破回踩 / 突破接受",
        doc_path="patterns/06_breakout_pullback_bop/README.md",
        phase=1,
        brooks_query_terms=("breakout", "pullback", "range"),
        vision_checklist=(
            "确认事前可见的重要边界已被日线强收盘越过并获得跟随（接受，非影线刺破）",
            "确认当前为回踩旧边界并守住（角色转换），旧反向假设已作废",
            "检查是否为事件跳空驱动或已远离突破位导致止损过宽/空间不足",
        ),
        detector=_detect_bop,
    ),
    PatternSpec(
        code="H3_L3",
        name_zh="三推 / 楔形压力（H3/L3）",
        doc_path="patterns/08_three_push_h3_l3/README.md",
        phase=1,
        brooks_query_terms=("wedge", "high 3", "reversal"),
        vision_checklist=(
            "确认存在清晰的三次推进（递增高点或递降低点）且后推效率减弱或重叠增加",
            "区分顺势楔形旗形延续 vs 趋势末端/区间边缘三推反转，避免单凭三次触碰逆势抄底摸顶",
            "检查是否已有反向信号 K 与明确结构失效位，以及是否可能演化为失败楔形延续",
        ),
        detector=_detect_three_push_and_range_edge,
    ),
    PatternSpec(
        code="RANGE_EDGE",
        name_zh="交易区间边缘二次入场",
        doc_path="patterns/04_range_edge_second_entry/README.md",
        phase=1,
        brooks_query_terms=("range", "double top", "reversal"),
        vision_checklist=(
            "确认成熟双向交易区间的清晰上沿与下沿，当前价格位于边缘而非区间中部",
            "检查是否出现二次测试/反向拒绝信号，防范第二腿陷阱（Second-Leg Trap）",
            "确认反向回到区间中轴/对侧边缘的空间 >= 1R",
        ),
        detector=None,  # Emitted jointly by _detect_three_push_and_range_edge to avoid duplicate sweeps
    ),
    PatternSpec(
        code="FAILED_BREAKOUT",
        name_zh="失败突破与高潮反转",
        doc_path="patterns/05_failed_breakout_climax/README.md",
        phase=1,
        brooks_query_terms=("reversal", "pressure", "invalidation"),
        vision_checklist=(
            "确认价格越过重要边界后缺乏跟随并强势收回区间内部",
            "区分真正失败突破 vs 强趋势中的短暂回踩（BOP 接受）",
            "记录反向确认与强突破延续的反证条件",
        ),
        detector=_detect_failed_breakout,
    ),
    # --- Phase 2 catalog specs (declarative now; plug in detectors without core refactor) ---
    PatternSpec(
        code="MTR",
        name_zh="主要趋势反转（Major Trend Reversal）",
        doc_path="patterns/07_mtr_reversal/README.md",
        phase=2,
        brooks_query_terms=("reversal", "pressure"),
        vision_checklist=(
            "先有趋势线破坏，再测试原趋势极值（更高低/更低高或双顶底），最后等待反向二次确认",
        ),
    ),
    PatternSpec(
        code="FINAL_FLAG",
        name_zh="最终旗形",
        doc_path="patterns/10_final_flag/README.md",
        phase=2,
        brooks_query_terms=("pullback", "reversal"),
        vision_checklist=("趋势后段横向紧压缩后最后一次冲刺乏力并迅速回落测试旗形",),
    ),
    PatternSpec(
        code="CHANNEL",
        name_zh="紧通道与宽通道",
        doc_path="patterns/12_channel/README.md",
        phase=2,
        brooks_query_terms=("pullback", "pressure"),
        vision_checklist=("区分紧通道（只顺势回调）与宽通道（双向高抛低吸但偏趋势方向）",),
    ),
    PatternSpec(
        code="INSIDE_BAR_2BR",
        name_zh="内包 K / IOI / 两根 K 线反转",
        doc_path="patterns/13_inside_bar_two_bar_reversal/README.md",
        phase=2,
        brooks_query_terms=("reversal", "pressure"),
        vision_checklist=("仅在关键位置和清晰背景中作为触发信号，不在区间噪音中孤立使用",),
    ),
    PatternSpec(
        code="TRIANGLE",
        name_zh="收缩/扩张三角形",
        doc_path="patterns/14_triangle_expanding_range/README.md",
        phase=2,
        brooks_query_terms=("range", "breakout"),
        vision_checklist=("确认多点收敛或扩张边界，关注第 4-5 推突破接受或失败突破",),
    ),
    PatternSpec(
        code="DOUBLE_TOP_BOTTOM",
        name_zh="双顶 / 双底",
        doc_path="patterns/15_double_top_bottom/README.md",
        phase=2,
        brooks_query_terms=("double top", "reversal"),
        vision_checklist=("确认两次有明显分离的测试，结合背景区分牛/熊旗延续与真正反转",),
    ),
    PatternSpec(
        code="HEAD_SHOULDERS",
        name_zh="头肩顶底 / 圆顶圆底",
        doc_path="patterns/16_head_shoulders_rounded/README.md",
        phase=2,
        brooks_query_terms=("reversal", "double top"),
        vision_checklist=("识别真实颈线与右肩控制权变化，多数头肩形态在趋势中其实是延续旗形",),
    ),
    PatternSpec(
        code="VCP",
        name_zh="波动率收缩形态（Minervini VCP）",
        doc_path="patterns/09_vcp_minervini/README.md",
        phase=2,
        brooks_query_terms=("breakout", "pullback"),
        vision_checklist=("独立体系：强势多头背景下波幅与量能逐级收缩，关注清晰 pivot 突破",),
    ),
    PatternSpec(
        code="OPENING_REVERSAL",
        name_zh="开盘反转",
        doc_path="patterns/11_opening_reversal/README.md",
        phase=2,
        brooks_query_terms=("reversal", "breakout"),
        vision_checklist=("低周期/日内为主：开盘第一波测试重要边界后失败反向确认",),
    ),
)

PATTERN_SPEC_BY_CODE: dict[str, PatternSpec] = {spec.code: spec for spec in PATTERN_SPECS}


def _load_brooks_examples(repo_root: Path) -> list[dict[str, Any]]:
    registry_path = repo_root / "knowledge" / "brooks_visual_examples.json"
    if not registry_path.is_file():
        return []
    try:
        from scripts.pa_visual_examples import load_registry

        return load_registry(registry_path)
    except Exception:
        import json

        data = json.loads(registry_path.read_text(encoding="utf-8"))
        return data.get("entries", data) if isinstance(data, dict) else list(data)


def match_brooks_examples(
    pattern_code: str,
    repo_root: Path,
    *,
    limit: int = 2,
) -> list[dict[str, Any]]:
    """Find curated Brooks visual teaching/counter examples for a pattern."""
    spec = PATTERN_SPEC_BY_CODE.get(pattern_code)
    if spec is None:
        return []
    entries = _load_brooks_examples(repo_root)
    scored: list[tuple[int, dict[str, Any]]] = []
    for entry in entries:
        haystack = " ".join(
            [
                str(entry.get("id", "")),
                str(entry.get("title", "")),
                str(entry.get("contrast_note", "")),
                *[str(c) for c in entry.get("concepts", [])],
            ]
        ).casefold()
        hits = sum(1 for term in spec.brooks_query_terms if term.casefold() in haystack)
        if hits > 0:
            scored.append(
                (
                    hits,
                    {
                        "id": entry.get("id", ""),
                        "title": entry.get("title", ""),
                        "page": entry.get("page"),
                        "contrast_note": entry.get("contrast_note", ""),
                        "usage": entry.get("usage", ""),
                    },
                )
            )
    scored.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in scored[:limit]]


def run_pattern_detectors(
    df: pd.DataFrame,
    ctx: FeatureContext,
    *,
    repo_root: Path,
    enabled_patterns: Sequence[str] | None = None,
) -> list[PatternHint]:
    """Run all active registered pattern hint detectors strictly causally."""
    allowed = {p.strip().upper() for p in enabled_patterns} if enabled_patterns else None
    raw_hints: list[PatternHint] = []
    seen_detectors: set[int] = set()

    for spec in PATTERN_SPECS:
        if spec.detector is None:
            continue
        if id(spec.detector) in seen_detectors:
            continue
        seen_detectors.add(id(spec.detector))
        raw_hints.extend(spec.detector(df, ctx))

    enriched: list[PatternHint] = []
    for hint in raw_hints:
        if allowed is not None and hint.pattern not in allowed:
            continue
        examples = match_brooks_examples(hint.pattern, repo_root, limit=2)
        enriched.append(
            PatternHint(
                pattern=hint.pattern,
                internal_label=hint.internal_label,
                direction=hint.direction,
                score=hint.score,
                a_leg_quality=hint.a_leg_quality,
                b_leg_class=hint.b_leg_class,
                lineage_id=hint.lineage_id,
                signal_bar_offset=hint.signal_bar_offset,
                stop_anchor_price=hint.stop_anchor_price,
                rationale=hint.rationale,
                brooks_examples=examples,
            )
        )
    enriched.sort(key=lambda item: item.score, reverse=True)
    return enriched
