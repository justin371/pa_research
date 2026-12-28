"""Exact OHLC geometry snapping, first-obstacle detection, space R, and META confluence."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from pa_research_screener.data_loader import slice_as_of
from pa_research_screener.models import QuantSnapshot, SnappedGeometry, VisionReview


_OBSTACLE_KINDS_LONG = frozenset(
    {"major_swing_high", "tr_high_60", "tr_high_120", "open_gap_resistance"}
)
_OBSTACLE_KINDS_SHORT = frozenset(
    {"major_swing_low", "tr_low_60", "tr_low_120", "open_gap_support"}
)


def _round_price(value: float) -> float:
    return round(float(value), 4)


def _compute_meta_confluence(
    quant: QuantSnapshot,
    anchor_price: float,
    atr: float,
) -> tuple[str, str, list[str]]:
    """Detect >=2 independent causal structural edges converging near anchor_price."""
    if atr <= 0:
        return "absent", "", []
    band = 0.75 * atr
    categories: dict[str, str] = {}

    for lvl in quant.key_levels:
        if abs(lvl.price - anchor_price) > band:
            continue
        if lvl.kind in {"ema20", "ema50", "ema200"}:
            cat = lvl.kind
        elif lvl.kind in {"major_swing_high", "major_swing_low"}:
            cat = "prior_swing_sr"
        elif lvl.kind.startswith("tr_"):
            cat = "range_boundary"
        elif lvl.kind.startswith("open_gap"):
            cat = "open_gap"
        else:
            cat = lvl.kind
        if cat not in categories:
            categories[cat] = f"{lvl.label}@{lvl.price:.2f}"

    components = sorted(categories.keys())
    if len(components) >= 2:
        zone_low = _round_price(anchor_price - 0.35 * atr)
        zone_high = _round_price(anchor_price + 0.35 * atr)
        return "present", f"{zone_low:.2f}-{zone_high:.2f}", components
    return "absent", "", components


def snap_trade_geometry(
    full_bars: pd.DataFrame,
    quant: QuantSnapshot,
    review: VisionReview,
    *,
    tick_buffer_atr: float = 0.05,
    default_rr_target: float = 2.0,
) -> SnappedGeometry | None:
    """Snap qualitative visual anchors onto exact causal OHLC prices <= as_of_date."""
    if (
        review.primary_pattern == "NONE"
        or review.direction == "no_valid_direction"
        or review.order_branch == "observation_only"
    ):
        return None

    bars = slice_as_of(full_bars, quant.as_of_date)
    if bars.empty:
        return None

    n = len(bars)
    sig_idx = max(0, min(n - 1, n - 1 + review.signal_bar_offset))
    sig_row = bars.iloc[sig_idx]
    latest_close = float(bars["Close"].iloc[-1])
    sig_high = float(sig_row["High"])
    sig_low = float(sig_row["Low"])
    sig_close = float(sig_row["Close"])

    atr = quant.atr14 if quant.atr14 > 0 else max(sig_high - sig_low, latest_close * 0.01, 0.01)
    buf = max(0.01, _round_price(atr * tick_buffer_atr))
    is_long = review.direction == "long"
    snap_notes: list[str] = []

    # 1. Entry trigger & reference price strictly from causal signal bar OHLC.
    if review.order_branch == "stop_confirmation":
        entry_trigger: float | None = (
            _round_price(sig_high + buf)
            if is_long
            else _round_price(max(0.01, sig_low - buf))
        )
        entry_reference = entry_trigger
        snap_notes.append(f"stop_confirmation snapped to signal bar[{review.signal_bar_offset}]")
    elif review.order_branch == "limit_retest":
        if is_long:
            raw_limit = max(sig_low, sig_close - 0.35 * atr)
            entry_trigger = _round_price(min(raw_limit, sig_high - 0.01))
        else:
            raw_limit = min(sig_high, sig_close + 0.35 * atr)
            entry_trigger = _round_price(max(raw_limit, sig_low + 0.01))
        entry_reference = entry_trigger
        snap_notes.append("limit_retest snapped inside signal bar causal range")
    else:  # market_close
        entry_trigger = None
        entry_reference = _round_price(latest_close)
        snap_notes.append("market_close referenced to cutoff bar Close")

    # 2. Structural stop snapped to recent causal swing extreme (and optional stop_zone_hint).
    recent_window = bars.iloc[max(0, sig_idx - 7) : n]
    if is_long:
        local_extreme = float(recent_window["Low"].min())
        candidate_stop = local_extreme - buf
        if review.stop_zone_hint is not None and review.stop_zone_hint < entry_reference:
            hint_dist = entry_reference - review.stop_zone_hint
            if 0.2 * atr <= hint_dist <= 4.5 * atr:
                # Snap hint to the nearest bar Low in the recent window if within 0.25 ATR.
                lows_arr = recent_window["Low"].to_numpy(dtype=float)
                nearest_low = float(lows_arr[int(np.argmin(np.abs(lows_arr - review.stop_zone_hint)))])
                if abs(nearest_low - review.stop_zone_hint) <= 0.25 * atr:
                    candidate_stop = nearest_low - buf
                    snap_notes.append(f"stop_zone_hint snapped to causal bar Low {nearest_low:.2f}")
                else:
                    candidate_stop = min(candidate_stop, review.stop_zone_hint - buf)
                    snap_notes.append("stop_zone_hint honored conservatively below entry")
        structural_stop = _round_price(max(0.01, candidate_stop))
        if structural_stop >= entry_reference:
            structural_stop = _round_price(max(0.01, entry_reference - max(0.5 * atr, buf * 2)))
            snap_notes.append("structural_stop clamped below entry_reference")
    else:
        local_extreme = float(recent_window["High"].max())
        candidate_stop = local_extreme + buf
        if review.stop_zone_hint is not None and review.stop_zone_hint > entry_reference:
            hint_dist = review.stop_zone_hint - entry_reference
            if 0.2 * atr <= hint_dist <= 4.5 * atr:
                highs_arr = recent_window["High"].to_numpy(dtype=float)
                nearest_high = float(highs_arr[int(np.argmin(np.abs(highs_arr - review.stop_zone_hint)))])
                if abs(nearest_high - review.stop_zone_hint) <= 0.25 * atr:
                    candidate_stop = nearest_high + buf
                    snap_notes.append(f"stop_zone_hint snapped to causal bar High {nearest_high:.2f}")
                else:
                    candidate_stop = max(candidate_stop, review.stop_zone_hint + buf)
                    snap_notes.append("stop_zone_hint honored conservatively above entry")
        structural_stop = _round_price(candidate_stop)
        if structural_stop <= entry_reference:
            structural_stop = _round_price(entry_reference + max(0.5 * atr, buf * 2))
            snap_notes.append("structural_stop clamped above entry_reference")

    risk_per_unit = abs(entry_reference - structural_stop)
    if not math.isfinite(risk_per_unit) or risk_per_unit <= 0:
        return None

    # 3. Nearest causal independent obstacle ahead of entry.
    min_clearance = 0.15 * risk_per_unit
    if is_long:
        obstacle_candidates = [
            lvl
            for lvl in quant.key_levels
            if lvl.kind in _OBSTACLE_KINDS_LONG and lvl.price > entry_reference + min_clearance
        ]
        obstacle_candidates.sort(key=lambda lvl: lvl.price)
    else:
        obstacle_candidates = [
            lvl
            for lvl in quant.key_levels
            if lvl.kind in _OBSTACLE_KINDS_SHORT and lvl.price < entry_reference - min_clearance
        ]
        obstacle_candidates.sort(key=lambda lvl: lvl.price, reverse=True)

    if obstacle_candidates:
        first_lvl = obstacle_candidates[0]
        first_obstacle = _round_price(first_lvl.price)
        first_obstacle_label = first_lvl.label
    else:
        first_obstacle = _round_price(
            entry_reference + default_rr_target * risk_per_unit
            if is_long
            else max(0.01, entry_reference - default_rr_target * risk_per_unit)
        )
        first_obstacle_label = "open_air_projection"
        snap_notes.append("no causal obstacle found ahead; projected open-air target")

    # Honor a more conservative obstacle_zone_hint from visual inspection when valid.
    if review.obstacle_zone_hint is not None:
        if is_long and entry_reference < review.obstacle_zone_hint < first_obstacle:
            first_obstacle = _round_price(review.obstacle_zone_hint)
            first_obstacle_label = "vision_conservative_obstacle"
            snap_notes.append("applied more conservative vision obstacle_zone_hint")
        elif (not is_long) and first_obstacle < review.obstacle_zone_hint < entry_reference:
            first_obstacle = _round_price(review.obstacle_zone_hint)
            first_obstacle_label = "vision_conservative_obstacle"
            snap_notes.append("applied more conservative vision obstacle_zone_hint")

    raw_space_r = (
        (first_obstacle - entry_reference) / risk_per_unit
        if is_long
        else (entry_reference - first_obstacle) / risk_per_unit
    )
    pre_entry_space_r = round(float(raw_space_r), 3)
    if pre_entry_space_r >= 1.0:
        space_status = "strict_ge_1R"
    elif pre_entry_space_r > 0.0:
        space_status = "borderline"
    else:
        space_status = "blocked"

    # 4. Target price: default Measured Move / R-multiple at least as far as first obstacle.
    if is_long:
        target_price = _round_price(
            max(first_obstacle, entry_reference + default_rr_target * risk_per_unit)
        )
        rough_rr = round((target_price - entry_reference) / risk_per_unit, 3)
    else:
        target_price = _round_price(
            max(0.01, min(first_obstacle, entry_reference - default_rr_target * risk_per_unit))
        )
        rough_rr = round((entry_reference - target_price) / risk_per_unit, 3)

    # 5. META confluence near pullback/signal anchor.
    anchor_price = sig_low if is_long else sig_high
    meta_status, meta_zone, meta_components = _compute_meta_confluence(quant, anchor_price, atr)

    return SnappedGeometry(
        entry_trigger=entry_trigger,
        entry_reference=entry_reference,
        structural_stop=structural_stop,
        first_obstacle=first_obstacle,
        first_obstacle_label=first_obstacle_label,
        target_price=target_price,
        risk_per_unit=_round_price(risk_per_unit),
        pre_entry_space_R=pre_entry_space_r,
        space_status=space_status,
        rough_R_R=rough_rr,
        meta_confluence=meta_status,
        meta_zone=meta_zone,
        meta_components=meta_components,
        snap_notes=snap_notes,
    )
