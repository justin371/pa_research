"""Stage 1 causal quantitative pre-filter and snapshot builder."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np
import pandas as pd

from pa_research_screener.data_loader import slice_as_of
from pa_research_screener.market_context import alignment_for_direction
from pa_research_screener.features import (
    classify_ema_slope,
    classify_market_cycle,
    compute_atr,
    compute_body_ratio,
    compute_ema,
    compute_overlap_ratio,
    detect_causal_swings,
    extract_structural_levels,
)
from pa_research_screener.models import QuantSnapshot, SymbolMetadata
from pa_research_screener.multi_timeframe import (
    analyze_weekly_context,
    evaluate_mtf_alignment,
)
from pa_research_screener.patterns_registry import FeatureContext, run_pattern_detectors


@dataclass(frozen=True)
class PrefilterConfig:
    """Configurable quantitative pre-filter thresholds aligned with Daily selection rules."""

    min_bars: int = 60
    two_year_bars: int = 504
    require_two_year_context: bool = False
    min_avg_20d_dollar_volume_usd: float = 50_000_000.0
    min_market_cap_usd: float = 3_000_000_000.0
    max_market_cap_usd: float = 100_000_000_000.0
    enforce_market_cap: bool = False
    exclude_earnings_3_sessions: bool = True
    require_pattern_hint: bool = False
    max_candidates: int = 25
    enabled_patterns: tuple[str, ...] | None = None
    max_phase: int = 2
    include_weekly_context: bool = True


def analyze_symbol_as_of(
    symbol: str,
    full_bars: pd.DataFrame,
    as_of_date: str | pd.Timestamp,
    *,
    repo_root: Path,
    metadata: SymbolMetadata | None = None,
    config: PrefilterConfig | None = None,
) -> QuantSnapshot | None:
    """Compute strictly causal features, coarse pattern hints, and pre-filter verdict."""
    cfg = config or PrefilterConfig()
    bars = slice_as_of(full_bars, as_of_date)
    if bars.empty:
        return None

    actual_date = pd.Timestamp(bars.index[-1]).strftime("%Y-%m-%d")
    meta = metadata or SymbolMetadata(symbol=symbol)
    bar_count = len(bars)
    daily_context_window = ">=2y" if bar_count >= cfg.two_year_bars else "<2y"

    closes = bars["Close"].to_numpy(dtype=float)
    volumes = bars["Volume"].to_numpy(dtype=float)
    dollar_vol_tail = closes[-min(20, bar_count) :] * volumes[-min(20, bar_count) :]
    avg_20d_dv = float(np.mean(dollar_vol_tail)) if dollar_vol_tail.size else 0.0

    ema20_arr = compute_ema(closes, 20)
    ema50_arr = compute_ema(closes, 50)
    ema200_arr = compute_ema(closes, 200) if bar_count >= 200 else None
    atr14_arr = compute_atr(bars, 14)

    latest_open = float(bars["Open"].iloc[-1])
    latest_high = float(bars["High"].iloc[-1])
    latest_low = float(bars["Low"].iloc[-1])
    latest_close = float(closes[-1])
    latest_vol = float(volumes[-1])
    latest_atr = float(atr14_arr[-1]) if atr14_arr.size else 0.0
    latest_ema20 = float(ema20_arr[-1])
    latest_ema50 = float(ema50_arr[-1])
    latest_ema200 = float(ema200_arr[-1]) if ema200_arr is not None else None

    ema20_slope = classify_ema_slope(ema20_arr, latest_atr, lookback=5, min_bars=20)
    ema50_slope = classify_ema_slope(ema50_arr, latest_atr, lookback=5, min_bars=50)
    ema200_slope = (
        classify_ema_slope(ema200_arr, latest_atr, lookback=10, min_bars=200)
        if ema200_arr is not None
        else "unknown"
    )

    if latest_atr > 0:
        diff_ema20 = (latest_close - latest_ema20) / latest_atr
        if diff_ema20 > 0.25:
            price_vs_ema20 = "above"
        elif diff_ema20 < -0.25:
            price_vs_ema20 = "below"
        else:
            price_vs_ema20 = "at_ema20"
    else:
        diff_ema20 = 0.0
        price_vs_ema20 = "unknown"

    latest_range = max(latest_high - latest_low, 0.0)
    signal_body_ratio = (
        abs(latest_close - latest_open) / latest_range if latest_range > 1e-12 else 0.0
    )
    signal_close_pos = (
        (latest_close - latest_low) / latest_range if latest_range > 1e-12 else 0.5
    )
    vol_tail_20 = volumes[-min(20, bar_count) :]
    avg_20d_vol = float(np.mean(vol_tail_20)) if vol_tail_20.size else 0.0
    volume_ratio_20 = (latest_vol / avg_20d_vol) if avg_20d_vol > 1e-9 else 1.0

    overlap_20 = compute_overlap_ratio(bars, 20)
    body_10 = compute_body_ratio(bars, 10)
    tail_60 = bars.iloc[-min(60, bar_count) :]
    tr_high_60 = float(tail_60["High"].max())
    tr_low_60 = float(tail_60["Low"].min())
    tr_span = tr_high_60 - tr_low_60
    tr_pos_60 = float((latest_close - tr_low_60) / tr_span) if tr_span > 1e-12 else 0.5

    market_cycle = classify_market_cycle(
        bars,
        ema20=ema20_arr,
        ema50=ema50_arr,
        ema20_slope=ema20_slope,
        ema50_slope=ema50_slope,
        overlap_ratio_20=overlap_20,
        atr14=latest_atr,
    )

    minor_swings = detect_causal_swings(bars, left=2, right=2)
    major_swings = detect_causal_swings(bars, left=5, right=5)
    key_levels = extract_structural_levels(
        bars,
        major_swings,
        ema20=latest_ema20,
        ema50=latest_ema50,
        ema200=latest_ema200,
        atr14=latest_atr,
    )

    ctx = FeatureContext(
        symbol=symbol,
        as_of_date=actual_date,
        ema20=ema20_arr,
        ema50=ema50_arr,
        ema200=ema200_arr,
        ema20_slope=ema20_slope,
        ema50_slope=ema50_slope,
        atr14=atr14_arr,
        overlap_ratio_20=overlap_20,
        tr_high_60=tr_high_60,
        tr_low_60=tr_low_60,
        tr_position_60=tr_pos_60,
        market_cycle_hint=market_cycle,
        minor_swings=minor_swings,
        major_swings=major_swings,
    )
    hints = run_pattern_detectors(
        bars,
        ctx,
        repo_root=repo_root,
        enabled_patterns=cfg.enabled_patterns,
        max_phase=cfg.max_phase,
    )

    weekly_ctx = (
        analyze_weekly_context(bars, actual_date, daily_atr14=latest_atr)
        if cfg.include_weekly_context
        else None
    )
    mtf_alignment, mtf_delta = (
        evaluate_mtf_alignment(weekly_ctx, hints[0].direction)
        if hints
        else ("unknown", 0.0)
    )

    reasons: list[str] = []
    passed = True
    if bar_count < cfg.min_bars:
        passed = False
        reasons.append(f"insufficient_bars:{bar_count}<{cfg.min_bars}")
    if cfg.require_two_year_context and daily_context_window != ">=2y":
        passed = False
        reasons.append(f"context_window_lt_2y:{bar_count}<{cfg.two_year_bars}")
    if avg_20d_dv < cfg.min_avg_20d_dollar_volume_usd:
        passed = False
        reasons.append(
            f"low_20d_dollar_volume:{avg_20d_dv:,.0f}<{cfg.min_avg_20d_dollar_volume_usd:,.0f}"
        )
    if cfg.enforce_market_cap:
        if meta.market_cap_usd is None:
            passed = False
            reasons.append("market_cap_missing")
        elif not (cfg.min_market_cap_usd <= meta.market_cap_usd <= cfg.max_market_cap_usd):
            passed = False
            reasons.append(f"market_cap_out_of_range:{meta.market_cap_usd:,.0f}")
    if cfg.exclude_earnings_3_sessions and meta.earnings_within_3_sessions == "yes":
        passed = False
        reasons.append(f"earnings_within_3_sessions:{meta.next_earnings_date}")
    if cfg.require_pattern_hint and not hints:
        passed = False
        reasons.append("no_coarse_pattern_hint")

    top_hint_score = hints[0].score if hints else 0.0
    cycle_bonus = 0.08 if market_cycle in {"strong_bull_trend", "strong_bear_trend", "broad_bull_channel", "broad_bear_channel"} else 0.03
    context_bonus = 0.05 if daily_context_window == ">=2y" else 0.0
    market_delta = 0.0
    if hints:
        mkt_align = alignment_for_direction(meta.market_state, hints[0].direction)
        if mkt_align == "aligned":
            market_delta = 0.05
        elif mkt_align == "counter":
            market_delta = -0.10
    sig_close_dir = (
        signal_close_pos
        if (not hints or hints[0].direction != "short")
        else (1.0 - signal_close_pos)
    )
    quality_tiebreak = 0.02 * signal_body_ratio + 0.015 * sig_close_dir
    liq_tiebreak = min(0.02, math.log10(max(avg_20d_dv, 1.0)) * 0.0018)
    prefilter_score = round(
        top_hint_score + cycle_bonus + context_bonus + mtf_delta + market_delta + quality_tiebreak + liq_tiebreak,
        4,
    )

    return QuantSnapshot(
        symbol=symbol,
        as_of_date=actual_date,
        bar_count=bar_count,
        daily_context_window=daily_context_window,
        open=latest_open,
        high=latest_high,
        low=latest_low,
        close=latest_close,
        volume=latest_vol,
        avg_20d_dollar_volume_usd=round(avg_20d_dv, 2),
        atr14=round(latest_atr, 6),
        ema20=round(latest_ema20, 6),
        ema50=round(latest_ema50, 6),
        ema200=round(latest_ema200, 6) if latest_ema200 is not None else None,
        ema20_slope=ema20_slope,
        ema50_slope=ema50_slope,
        ema200_slope=ema200_slope,
        price_vs_ema20=price_vs_ema20,
        overlap_ratio_20=round(overlap_20, 4),
        body_ratio_10=round(body_10, 4),
        tr_high_60=round(tr_high_60, 6),
        tr_low_60=round(tr_low_60, 6),
        tr_position_60=round(tr_pos_60, 4),
        market_cycle_hint=market_cycle,
        swings=major_swings[-12:],
        key_levels=key_levels[:14],
        pattern_hints=hints,
        prefilter_passed=passed,
        prefilter_reasons=reasons,
        prefilter_score=prefilter_score,
        metadata=meta,
        weekly_context=weekly_ctx.to_dict() if weekly_ctx is not None else None,
        mtf_alignment=mtf_alignment,
        signal_body_ratio=round(signal_body_ratio, 4),
        signal_close_pos=round(signal_close_pos, 4),
        volume_ratio_20=round(volume_ratio_20, 4),
        ema20_distance_atr=round(diff_ema20, 4),
    )


def run_prefilter(
    universe: Mapping[str, pd.DataFrame],
    as_of_date: str | pd.Timestamp,
    *,
    repo_root: Path,
    metadata_by_symbol: Mapping[str, SymbolMetadata] | None = None,
    config: PrefilterConfig | None = None,
) -> tuple[list[QuantSnapshot], list[QuantSnapshot]]:
    """Run causal pre-filter across all symbols; returns (passed_top_n, all_snapshots)."""
    cfg = config or PrefilterConfig()
    meta_map = metadata_by_symbol or {}
    snapshots: list[QuantSnapshot] = []
    for symbol in sorted(universe.keys()):
        snap = analyze_symbol_as_of(
            symbol,
            universe[symbol],
            as_of_date,
            repo_root=repo_root,
            metadata=meta_map.get(symbol),
            config=cfg,
        )
        if snap is not None:
            snapshots.append(snap)

    snapshots.sort(
        key=lambda item: (
            item.prefilter_passed,
            item.prefilter_score,
            item.avg_20d_dollar_volume_usd,
            item.symbol,
        ),
        reverse=True,
    )
    passed = [item for item in snapshots if item.prefilter_passed]
    if cfg.max_candidates > 0:
        passed = passed[: cfg.max_candidates]
    return passed, snapshots
