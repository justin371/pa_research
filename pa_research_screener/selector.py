"""Hard selection gates, lineage deduplication, and top-K daily stock ranking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import pandas as pd

from pa_research_screener.geometry import snap_trade_geometry
from pa_research_screener.market_context import alignment_for_direction
from pa_research_screener.models import (
    AiReplayContract,
    H_L_LABELS,
    QuantSnapshot,
    ScreenedCandidate,
    VisionReview,
)
from pa_research_screener.multi_timeframe import WeeklyContext, evaluate_mtf_alignment


@dataclass(frozen=True)
class StrategyProfile:
    """Empirically calibrated strategy preset combining pattern scope, gates, and exits."""

    name: str
    description: str
    enabled_patterns: tuple[str, ...] | None = None
    default_rr_target: float = 2.0
    max_hold_bars: int = 15
    entry_expiry_bars: int = 10
    block_counter_weekly_mtf: bool = True
    block_counter_market_regime: bool = True
    risk_per_trade_pct: float = 0.01
    max_open_positions: int = 5
    max_per_sector: int = 2
    min_signal_body_ratio: float = 0.0
    min_signal_close_strength: float = 0.0
    max_ema20_extension_atr: float | None = None
    require_strong_a_leg: bool = False
    breakeven_at_r: float | None = None
    partial_take_profit_r: float | None = None
    partial_take_profit_frac: float = 0.5
    trail_ema20_after_r: float | None = None
    exit_before_earnings_sessions: int | None = None


STRATEGY_PROFILES: dict[str, StrategyProfile] = {
    "default": StrategyProfile(
        name="default",
        description="General multi-pattern Al Brooks screening with Weekly MTF & Macro Regime hard gates.",
        enabled_patterns=None,
        default_rr_target=2.0,
        max_hold_bars=15,
        entry_expiry_bars=10,
        block_counter_weekly_mtf=True,
        block_counter_market_regime=True,
        risk_per_trade_pct=0.01,
        max_open_positions=5,
        max_per_sector=2,
    ),
    "bop_swing": StrategyProfile(
        name="bop_swing",
        description=(
            "Breakout Pullback (BOP) swing profile with Macro Regime + Weekly MTF gates, "
            "2.5R target, 25-bar hold, 3-bar entry expiry, 1.0% risk / 5 max slots. "
            "Requires Stage 2 visual review to filter climactic EMA20 overextension and range traps."
        ),
        enabled_patterns=("BOP",),
        default_rr_target=2.5,
        max_hold_bars=25,
        entry_expiry_bars=3,
        block_counter_weekly_mtf=True,
        block_counter_market_regime=True,
        risk_per_trade_pct=0.01,
        max_open_positions=5,
        max_per_sector=2,
    ),
    "bop_swing_growth": StrategyProfile(
        name="bop_swing_growth",
        description=(
            "Higher-sizing BOP swing profile (1.5% risk / 6 max slots) with identical "
            "Macro Regime + Weekly MTF gates, 2.5R target, 25-bar hold, and 3-bar entry expiry. "
            "Requires Stage 2 visual review."
        ),
        enabled_patterns=("BOP",),
        default_rr_target=2.5,
        max_hold_bars=25,
        entry_expiry_bars=3,
        block_counter_weekly_mtf=True,
        block_counter_market_regime=True,
        risk_per_trade_pct=0.015,
        max_open_positions=6,
        max_per_sector=2,
    ),
    "abc_pullback": StrategyProfile(
        name="abc_pullback",
        description=(
            "Signal-bar purified ABC_CONT (H1/H2/L1/L2) trend-continuation profile: requires strong A-leg, "
            "controlled B-leg, signal body>=0.45, close strength>=0.65, EMA20 ext<=2.2 ATR, 2.5R / 25d hold "
            "(3/4 positive Walk-Forward folds on 349-stock NautilusTrader benchmark)."
        ),
        enabled_patterns=("ABC_CONT",),
        default_rr_target=2.5,
        max_hold_bars=25,
        entry_expiry_bars=3,
        block_counter_weekly_mtf=True,
        block_counter_market_regime=True,
        risk_per_trade_pct=0.01,
        max_open_positions=5,
        max_per_sector=2,
        min_signal_body_ratio=0.45,
        min_signal_close_strength=0.65,
        max_ema20_extension_atr=2.2,
        require_strong_a_leg=True,
    ),
    "failed_bo_reversal": StrategyProfile(
        name="failed_bo_reversal",
        description=(
            "Signal-bar purified FAILED_BREAKOUT profile: requires body>=0.45, close strength>=0.65, "
            "2.0R / 15d hold, Macro & Weekly MTF gates (3/4 positive WF folds, low 2.78% Max DD on 349-stock benchmark)."
        ),
        enabled_patterns=("FAILED_BREAKOUT",),
        default_rr_target=2.0,
        max_hold_bars=15,
        entry_expiry_bars=3,
        block_counter_weekly_mtf=True,
        block_counter_market_regime=True,
        risk_per_trade_pct=0.01,
        max_open_positions=5,
        max_per_sector=2,
        min_signal_body_ratio=0.45,
        min_signal_close_strength=0.65,
    ),
    "channel_swing": StrategyProfile(
        name="channel_swing",
        description=(
            "Signal-bar purified CHANNEL continuation profile: requires body>=0.40, close strength>=0.60, "
            "EMA20 ext<=2.2 ATR, 2.5R / 25d hold, Macro & Weekly MTF gates (3/4 positive WF folds on 349-stock benchmark)."
        ),
        enabled_patterns=("CHANNEL",),
        default_rr_target=2.5,
        max_hold_bars=25,
        entry_expiry_bars=3,
        block_counter_weekly_mtf=True,
        block_counter_market_regime=True,
        risk_per_trade_pct=0.01,
        max_open_positions=5,
        max_per_sector=2,
        min_signal_body_ratio=0.40,
        min_signal_close_strength=0.60,
        max_ema20_extension_atr=2.2,
    ),
    "multi_pa_purified": StrategyProfile(
        name="multi_pa_purified",
        description=(
            "Diversified multi-pattern purified preset combining ABC_CONT + CHANNEL + FAILED_BREAKOUT "
            "with strict signal-bar body/close quality, EMA20 extension cap, and Macro/Weekly gates."
        ),
        enabled_patterns=("ABC_CONT", "CHANNEL", "FAILED_BREAKOUT"),
        default_rr_target=2.5,
        max_hold_bars=25,
        entry_expiry_bars=3,
        block_counter_weekly_mtf=True,
        block_counter_market_regime=True,
        risk_per_trade_pct=0.01,
        max_open_positions=5,
        max_per_sector=2,
        min_signal_body_ratio=0.45,
        min_signal_close_strength=0.65,
        max_ema20_extension_atr=2.2,
        require_strong_a_leg=True,
    ),
}


def resolve_strategy_profile(name: str | None) -> StrategyProfile:
    """Look up a registered StrategyProfile by name (defaults to 'default')."""
    key = (name or "default").strip().lower()
    if key not in STRATEGY_PROFILES:
        valid = ", ".join(sorted(STRATEGY_PROFILES.keys()))
        raise ValueError(f"Unknown strategy profile {name!r}; expected one of: {valid}")
    return STRATEGY_PROFILES[key]


@dataclass(frozen=True)
class SelectionConfig:
    """Configurable Stage 3 stock selection gates and ranking parameters."""

    top_k: int = 5
    min_space_r: float = 1.0
    min_confidence: float = 0.45
    enforce_hl_ema_gate: bool = True
    block_counter_weekly_mtf: bool = True
    block_counter_market_regime: bool = True
    require_two_year_for_actionable: bool = False
    default_rr_target: float = 2.0
    max_hold_bars: int = 15
    default_gap_policy: str = "skip"
    min_signal_body_ratio: float = 0.0
    min_signal_close_strength: float = 0.0
    max_ema20_extension_atr: float | None = None
    require_strong_a_leg: bool = False


def evaluate_hl_ema_slope_gate(quant: QuantSnapshot, review: VisionReview) -> str:
    """Apply the canonical Daily EMA20/EMA50 slope gate for H1/H2/L1/L2 labels."""
    if review.internal_label not in H_L_LABELS:
        return "not_applicable"
    s20, s50 = quant.ema20_slope, quant.ema50_slope
    if "unknown" in {s20, s50}:
        return "pending"
    if review.internal_label in {"H1", "H2"}:
        return "long_pass" if (s20 == "up" and s50 == "up") else "fail_flat_or_opposite"
    return "short_pass" if (s20 == "down" and s50 == "down") else "fail_flat_or_opposite"


def _resolve_lineage_id(quant: QuantSnapshot, review: VisionReview) -> str:
    for hint in quant.pattern_hints:
        if hint.pattern == review.primary_pattern and hint.direction == review.direction and hint.lineage_id:
            return hint.lineage_id
    return f"{quant.symbol}:{review.primary_pattern}:{review.direction}:{quant.as_of_date}"


def _compute_rank_score(
    quant: QuantSnapshot,
    review: VisionReview,
    space_r: float | None,
    meta_confluence: str,
    mtf_alignment: str = "unknown",
) -> float:
    score = review.confidence * 0.50
    if space_r is not None and space_r > 0:
        score += min(space_r, 3.0) / 3.0 * 0.22
    if meta_confluence == "present":
        score += 0.10
    if quant.daily_context_window == ">=2y":
        score += 0.06
    if review.a_leg_quality == "strong":
        score += 0.06
    elif review.a_leg_quality == "ordinary":
        score += 0.02
    if review.b_leg_class == "controlled":
        score += 0.06
    elif review.b_leg_class == "deep_but_late_controlled":
        score += 0.02
    if mtf_alignment == "aligned":
        score += 0.05
    return round(min(1.0, score), 4)


def select_candidates(
    universe: Mapping[str, pd.DataFrame],
    snapshots_by_symbol: Mapping[str, QuantSnapshot],
    reviews: Sequence[VisionReview],
    *,
    review_chart_paths: Mapping[str, str] | None = None,
    config: SelectionConfig | None = None,
) -> tuple[list[ScreenedCandidate], list[ScreenedCandidate]]:
    """Snap geometry, apply hard gates, deduplicate lineages, and select Top-K stocks.

    Returns ``(selected_actionable_top_k, all_evaluated_candidates)``.
    """
    cfg = config or SelectionConfig()
    chart_map = review_chart_paths or {}
    evaluated: list[ScreenedCandidate] = []

    for review in reviews:
        quant = snapshots_by_symbol.get(review.symbol)
        bars = universe.get(review.symbol)
        if quant is None or bars is None:
            continue

        sample_id = f"AI-{quant.as_of_date.replace('-', '')}-{quant.symbol}-{review.primary_pattern}"
        lineage_id = _resolve_lineage_id(quant, review)
        hl_gate = evaluate_hl_ema_slope_gate(quant, review)
        geom = snap_trade_geometry(
            bars,
            quant,
            review,
            default_rr_target=cfg.default_rr_target,
        )

        reasons: list[str] = []
        decision = "actionable"

        weekly_obj = (
            WeeklyContext.from_dict(quant.weekly_context)
            if isinstance(quant.weekly_context, Mapping)
            else None
        )
        review_mtf_alignment, _ = evaluate_mtf_alignment(weekly_obj, review.direction)

        # 1. Hard rejections (no valid pattern/direction or prefilter failure)
        if not quant.prefilter_passed:
            decision = "rejected"
            reasons.extend(f"prefilter:{r}" for r in quant.prefilter_reasons)
        elif review.primary_pattern == "NONE" or review.direction == "no_valid_direction":
            decision = "rejected"
            reasons.append("no_valid_pattern_or_direction")
        elif quant.metadata.earnings_within_3_sessions == "yes":
            decision = "valid_no_trade"
            reasons.append(f"earnings_within_3_sessions:{quant.metadata.next_earnings_date}")

        # 2. Observation-only checks (missing evidence / EMA gate / low visual clarity)
        if decision == "actionable":
            if review.order_branch == "observation_only" or geom is None:
                decision = "observation_only"
                reasons.append("observation_only_order_branch")
            if cfg.enforce_hl_ema_gate and hl_gate in {"fail_flat_or_opposite", "pending"}:
                decision = "observation_only"
                reasons.append(f"h_l_ema_slope_gate:{hl_gate}")
            if cfg.require_two_year_for_actionable and quant.daily_context_window != ">=2y":
                decision = "observation_only"
                reasons.append(f"context_window:{quant.daily_context_window}")
            if review.confidence < cfg.min_confidence:
                decision = "observation_only"
                reasons.append(f"confidence_below_min:{review.confidence:.2f}<{cfg.min_confidence:.2f}")
            if cfg.min_signal_body_ratio > 0.0 and quant.signal_body_ratio < cfg.min_signal_body_ratio:
                decision = "observation_only"
                reasons.append(
                    f"weak_signal_bar_body:{quant.signal_body_ratio:.2f}<{cfg.min_signal_body_ratio:.2f}"
                )
            if cfg.min_signal_close_strength > 0.0:
                close_strength = (
                    quant.signal_close_pos
                    if review.direction == "long"
                    else (1.0 - quant.signal_close_pos)
                )
                if close_strength < cfg.min_signal_close_strength:
                    decision = "observation_only"
                    reasons.append(
                        f"weak_signal_bar_close:{close_strength:.2f}<{cfg.min_signal_close_strength:.2f}"
                    )
            if cfg.max_ema20_extension_atr is not None:
                signed_ext = (
                    quant.ema20_distance_atr
                    if review.direction == "long"
                    else -quant.ema20_distance_atr
                )
                if signed_ext > cfg.max_ema20_extension_atr:
                    decision = "observation_only"
                    reasons.append(
                        f"ema20_overextended:{signed_ext:.2f}ATR>{cfg.max_ema20_extension_atr:.2f}ATR"
                    )
            if cfg.require_strong_a_leg and review.primary_pattern == "ABC_CONT":
                if review.a_leg_quality != "strong" or review.b_leg_class != "controlled":
                    decision = "observation_only"
                    reasons.append(
                        f"abc_leg_quality_gate:a={review.a_leg_quality},b={review.b_leg_class}"
                    )

        # 3. Hard trade-veto gates (counter-Weekly MTF, counter-Market Regime & >= 1R pre-entry space)
        if decision == "actionable" and cfg.block_counter_weekly_mtf and review_mtf_alignment == "counter":
            decision = "valid_no_trade"
            w_bias = weekly_obj.weekly_bias if weekly_obj is not None else "unknown"
            reasons.append(f"counter_weekly_trend:weekly={w_bias},daily={review.direction}")
        market_alignment = alignment_for_direction(quant.metadata.market_state, review.direction)
        if decision == "actionable" and cfg.block_counter_market_regime and market_alignment == "counter":
            decision = "valid_no_trade"
            reasons.append(
                f"counter_market_regime:market={quant.metadata.market_state},daily={review.direction}"
            )
        if decision == "actionable" and geom is not None:
            if geom.pre_entry_space_R < cfg.min_space_r:
                decision = "valid_no_trade"
                reasons.append(
                    f"insufficient_space_to_first_obstacle:{geom.pre_entry_space_R:.2f}R<{cfg.min_space_r:.2f}R"
                )

        if decision == "actionable":
            reasons.append("all_hard_gates_passed")

        rank_score = _compute_rank_score(
            quant,
            review,
            geom.pre_entry_space_R if geom is not None else None,
            geom.meta_confluence if geom is not None else "absent",
            mtf_alignment=review_mtf_alignment,
        )
        evaluated.append(
            ScreenedCandidate(
                sample_id=sample_id,
                symbol=quant.symbol,
                as_of_date=quant.as_of_date,
                lineage_id=lineage_id,
                decision=decision,
                decision_reasons=reasons,
                rank_score=rank_score,
                h_l_ema_slope_gate=hl_gate,
                quant=quant,
                review=review,
                geometry=geom,
                review_chart_path=chart_map.get(quant.symbol, ""),
                annotated_chart_path="",
            )
        )

    # Sort highest rank first, prioritizing actionable > valid_no_trade > observation_only > rejected.
    order_priority = {"actionable": 0, "valid_no_trade": 1, "observation_only": 2, "rejected": 3}
    evaluated.sort(
        key=lambda c: (order_priority.get(c.decision, 9), -c.rank_score, c.symbol)
    )

    # Lineage deduplication + Top-K selection among actionable candidates.
    selected: list[ScreenedCandidate] = []
    seen_lineages: set[str] = set()
    final_all: list[ScreenedCandidate] = []

    for cand in evaluated:
        if cand.decision == "actionable":
            lineage_key = cand.lineage_id.casefold()
            if lineage_key in seen_lineages:
                final_all.append(
                    ScreenedCandidate(
                        sample_id=cand.sample_id,
                        symbol=cand.symbol,
                        as_of_date=cand.as_of_date,
                        lineage_id=cand.lineage_id,
                        decision="observation_only",
                        decision_reasons=[*cand.decision_reasons, "duplicate_lineage_suppressed"],
                        rank_score=cand.rank_score,
                        h_l_ema_slope_gate=cand.h_l_ema_slope_gate,
                        quant=cand.quant,
                        review=cand.review,
                        geometry=cand.geometry,
                        review_chart_path=cand.review_chart_path,
                        annotated_chart_path=cand.annotated_chart_path,
                    )
                )
                continue
            seen_lineages.add(lineage_key)
            if len(selected) < cfg.top_k:
                selected.append(cand)
                final_all.append(cand)
            else:
                final_all.append(
                    ScreenedCandidate(
                        sample_id=cand.sample_id,
                        symbol=cand.symbol,
                        as_of_date=cand.as_of_date,
                        lineage_id=cand.lineage_id,
                        decision="observation_only",
                        decision_reasons=[*cand.decision_reasons, f"ranked_below_top_{cfg.top_k}"],
                        rank_score=cand.rank_score,
                        h_l_ema_slope_gate=cand.h_l_ema_slope_gate,
                        quant=cand.quant,
                        review=cand.review,
                        geometry=cand.geometry,
                        review_chart_path=cand.review_chart_path,
                        annotated_chart_path=cand.annotated_chart_path,
                    )
                )
        else:
            final_all.append(cand)

    return selected, final_all


def candidates_to_replay_contracts(
    candidates: Sequence[ScreenedCandidate],
    *,
    max_hold_bars: int = 15,
    gap_policy: str = "skip",
) -> list[AiReplayContract]:
    """Project actionable ScreenedCandidates into frozen pre-entry AiReplayContracts."""
    contracts: list[AiReplayContract] = []
    for cand in candidates:
        if cand.decision != "actionable" or cand.geometry is None:
            continue
        geom = cand.geometry
        effective_gap_policy = (
            "not_applicable" if cand.review.order_branch == "market_close" else gap_policy
        )
        contracts.append(
            AiReplayContract(
                sample_id=cand.sample_id,
                symbol=cand.symbol,
                decision_date=cand.as_of_date,
                direction=cand.review.direction,
                primary_pattern=cand.review.primary_pattern,
                internal_label=cand.review.internal_label,
                market_cycle=cand.review.market_cycle,
                order_branch=cand.review.order_branch,
                entry_trigger=geom.entry_trigger,
                structural_stop=geom.structural_stop,
                first_obstacle=geom.first_obstacle,
                target_price=geom.target_price,
                max_hold_bars=max_hold_bars,
                gap_policy=effective_gap_policy,
                label_source=cand.review.label_source,
                reviewer_id=cand.review.reviewer_id,
                daily_context_window=cand.quant.daily_context_window,
                event_context=cand.quant.metadata.event_context,
                lineage_id=cand.lineage_id,
                daily_ema20_slope=cand.quant.ema20_slope,
                daily_ema50_slope=cand.quant.ema50_slope,
                h_l_ema_slope_gate=cand.h_l_ema_slope_gate,
                meta_confluence=geom.meta_confluence,
                meta_zone=geom.meta_zone,
                meta_components=";".join(geom.meta_components),
                pre_entry_space_R=geom.pre_entry_space_R,
                space_status=geom.space_status,
                chart_sha256=cand.review.chart_sha256,
                confidence=cand.review.confidence,
            )
        )
    return contracts
