"""Data models, canonical enums, and JSON serialization for pa_research_screener."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping


SCREENER_VERSION = "0.1.0"

MARKET_CYCLES = (
    "strong_bull_trend",
    "strong_bear_trend",
    "broad_bull_channel",
    "broad_bear_channel",
    "trading_range",
    "transition_or_climax",
    "unknown",
)

SUPPORTED_PRIMARY_PATTERNS = (
    "ABC_CONT",
    "BOP",
    "H3_L3",
    "RANGE_EDGE",
    "FAILED_BREAKOUT",
    "MTR",
    "FINAL_FLAG",
    "CHANNEL",
    "INSIDE_BAR_2BR",
    "TRIANGLE",
    "DOUBLE_TOP_BOTTOM",
    "HEAD_SHOULDERS",
    "VCP",
    "OPENING_REVERSAL",
    "NONE",
)

PHASE1_ACTIVE_PATTERNS = (
    "ABC_CONT",
    "BOP",
    "H3_L3",
    "RANGE_EDGE",
    "FAILED_BREAKOUT",
)

PHASE2_ACTIVE_PATTERNS = (
    "MTR",
    "FINAL_FLAG",
    "CHANNEL",
    "INSIDE_BAR_2BR",
    "TRIANGLE",
    "DOUBLE_TOP_BOTTOM",
    "HEAD_SHOULDERS",
    "VCP",
    "OPENING_REVERSAL",
)

ALL_ACTIVE_PATTERNS = PHASE1_ACTIVE_PATTERNS + PHASE2_ACTIVE_PATTERNS

SUPPORTED_INTERNAL_LABELS = ("H1", "H2", "L1", "L2", "H3", "L3", "none", "pending")
H_L_LABELS = frozenset({"H1", "H2", "L1", "L2"})
THIRD_PUSH_LABELS = frozenset({"H3", "L3"})

SUPPORTED_DIRECTIONS = ("long", "short", "no_valid_direction")
SUPPORTED_ORDER_BRANCHES = (
    "stop_confirmation",
    "limit_retest",
    "market_close",
    "observation_only",
)
SUPPORTED_GAP_POLICIES = ("accept_open", "skip", "flag_only", "not_applicable")
SUPPORTED_EMA_SLOPES = ("up", "flat", "down", "unknown")
SUPPORTED_A_LEG_QUALITY = ("strong", "ordinary", "weak", "not_applicable", "unknown")
SUPPORTED_B_LEG_CLASS = (
    "controlled",
    "deep_but_late_controlled",
    "uncontrolled",
    "not_applicable",
    "unknown",
)
SUPPORTED_SPACE_STATUSES = (
    "strict_ge_1R",
    "borderline",
    "blocked",
    "unknown",
)
SUPPORTED_DECISIONS = ("actionable", "valid_no_trade", "observation_only", "rejected")

# Explicitly excludes "human_chart_review" so AI/automated reviews never spoof human contracts.
SUPPORTED_AI_LABEL_SOURCES = (
    "ai_visual_review",
    "hybrid_ai_code_review",
    "algorithmic_heuristic_v1",
    "external_vision_cli",
)


@dataclass(frozen=True)
class SymbolMetadata:
    """Optional offline universe/event metadata bound to a symbol."""

    symbol: str
    market_cap_usd: float | None = None
    market_cap_as_of: str = ""
    market_cap_source: str = "unavailable"
    next_earnings_date: str | None = None
    earnings_within_3_sessions: str = "unknown"
    sector: str = "unknown"
    sector_state: str = "unknown"
    market_state: str = "unknown"
    event_context: str = "event_context_pending"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SymbolMetadata":
        return cls(
            symbol=str(data.get("symbol", "")).strip().upper(),
            market_cap_usd=(
                float(data["market_cap_usd"])
                if data.get("market_cap_usd") not in (None, "")
                else None
            ),
            market_cap_as_of=str(data.get("market_cap_as_of", "")).strip(),
            market_cap_source=str(data.get("market_cap_source", "unavailable")).strip(),
            next_earnings_date=(
                str(data["next_earnings_date"]).strip()
                if data.get("next_earnings_date") not in (None, "")
                else None
            ),
            earnings_within_3_sessions=str(
                data.get("earnings_within_3_sessions", "unknown")
            ).strip(),
            sector=str(data.get("sector", "unknown")).strip(),
            sector_state=str(data.get("sector_state", "unknown")).strip(),
            market_state=str(data.get("market_state", "unknown")).strip(),
            event_context=str(
                data.get("event_context", "event_context_pending")
            ).strip(),
        )


@dataclass(frozen=True)
class SwingPivot:
    """Strictly causal swing high/low confirmed only after `right` bars <= as_of_date."""

    bar_index: int
    date: str
    price: float
    kind: str  # "high" | "low"
    strength: int
    confirmed_bar_index: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SwingPivot":
        return cls(
            bar_index=int(data["bar_index"]),
            date=str(data["date"]),
            price=float(data["price"]),
            kind=str(data["kind"]),
            strength=int(data["strength"]),
            confirmed_bar_index=int(data["confirmed_bar_index"]),
        )


@dataclass(frozen=True)
class StructuralLevel:
    """Causal support/resistance/magnet level visible at or before as_of_date."""

    price: float
    kind: str
    source_date: str
    distance_atr: float
    label: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StructuralLevel":
        return cls(
            price=float(data["price"]),
            kind=str(data["kind"]),
            source_date=str(data["source_date"]),
            distance_atr=float(data["distance_atr"]),
            label=str(data["label"]),
        )


@dataclass(frozen=True)
class PatternHint:
    """Coarse algorithmic structural hint for pre-filtering and baseline comparison."""

    pattern: str
    internal_label: str
    direction: str
    score: float
    a_leg_quality: str
    b_leg_class: str
    lineage_id: str
    signal_bar_offset: int = 0
    stop_anchor_price: float | None = None
    rationale: str = ""
    brooks_examples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PatternHint":
        return cls(
            pattern=str(data["pattern"]),
            internal_label=str(data.get("internal_label", "none")),
            direction=str(data.get("direction", "no_valid_direction")),
            score=float(data.get("score", 0.0)),
            a_leg_quality=str(data.get("a_leg_quality", "unknown")),
            b_leg_class=str(data.get("b_leg_class", "unknown")),
            lineage_id=str(data.get("lineage_id", "")),
            signal_bar_offset=int(data.get("signal_bar_offset", 0)),
            stop_anchor_price=(
                float(data["stop_anchor_price"])
                if data.get("stop_anchor_price") not in (None, "")
                else None
            ),
            rationale=str(data.get("rationale", "")),
            brooks_examples=list(data.get("brooks_examples", [])),
        )


@dataclass(frozen=True)
class QuantSnapshot:
    """Causal quantitative summary strictly computed on bars <= as_of_date."""

    symbol: str
    as_of_date: str
    bar_count: int
    daily_context_window: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    avg_20d_dollar_volume_usd: float
    atr14: float
    ema20: float
    ema50: float
    ema200: float | None
    ema20_slope: str
    ema50_slope: str
    ema200_slope: str
    price_vs_ema20: str
    overlap_ratio_20: float
    body_ratio_10: float
    tr_high_60: float
    tr_low_60: float
    tr_position_60: float
    market_cycle_hint: str
    swings: list[SwingPivot]
    key_levels: list[StructuralLevel]
    pattern_hints: list[PatternHint]
    prefilter_passed: bool
    prefilter_reasons: list[str]
    prefilter_score: float
    metadata: SymbolMetadata
    weekly_context: dict[str, Any] | None = None
    mtf_alignment: str = "unknown"
    signal_body_ratio: float = 0.0
    signal_close_pos: float = 0.5
    volume_ratio_20: float = 1.0
    ema20_distance_atr: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "as_of_date": self.as_of_date,
            "bar_count": self.bar_count,
            "daily_context_window": self.daily_context_window,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "avg_20d_dollar_volume_usd": self.avg_20d_dollar_volume_usd,
            "atr14": self.atr14,
            "ema20": self.ema20,
            "ema50": self.ema50,
            "ema200": self.ema200,
            "ema20_slope": self.ema20_slope,
            "ema50_slope": self.ema50_slope,
            "ema200_slope": self.ema200_slope,
            "price_vs_ema20": self.price_vs_ema20,
            "overlap_ratio_20": self.overlap_ratio_20,
            "body_ratio_10": self.body_ratio_10,
            "tr_high_60": self.tr_high_60,
            "tr_low_60": self.tr_low_60,
            "tr_position_60": self.tr_position_60,
            "market_cycle_hint": self.market_cycle_hint,
            "swings": [item.to_dict() for item in self.swings],
            "key_levels": [item.to_dict() for item in self.key_levels],
            "pattern_hints": [item.to_dict() for item in self.pattern_hints],
            "prefilter_passed": self.prefilter_passed,
            "prefilter_reasons": list(self.prefilter_reasons),
            "prefilter_score": self.prefilter_score,
            "metadata": self.metadata.to_dict(),
            "weekly_context": dict(self.weekly_context) if self.weekly_context is not None else None,
            "mtf_alignment": self.mtf_alignment,
            "signal_body_ratio": self.signal_body_ratio,
            "signal_close_pos": self.signal_close_pos,
            "volume_ratio_20": self.volume_ratio_20,
            "ema20_distance_atr": self.ema20_distance_atr,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "QuantSnapshot":
        return cls(
            symbol=str(data["symbol"]),
            as_of_date=str(data["as_of_date"]),
            bar_count=int(data["bar_count"]),
            daily_context_window=str(data["daily_context_window"]),
            open=float(data["open"]),
            high=float(data["high"]),
            low=float(data["low"]),
            close=float(data["close"]),
            volume=float(data["volume"]),
            avg_20d_dollar_volume_usd=float(data["avg_20d_dollar_volume_usd"]),
            atr14=float(data["atr14"]),
            ema20=float(data["ema20"]),
            ema50=float(data["ema50"]),
            ema200=(
                float(data["ema200"])
                if data.get("ema200") not in (None, "")
                else None
            ),
            ema20_slope=str(data["ema20_slope"]),
            ema50_slope=str(data["ema50_slope"]),
            ema200_slope=str(data["ema200_slope"]),
            price_vs_ema20=str(data["price_vs_ema20"]),
            overlap_ratio_20=float(data["overlap_ratio_20"]),
            body_ratio_10=float(data["body_ratio_10"]),
            tr_high_60=float(data["tr_high_60"]),
            tr_low_60=float(data["tr_low_60"]),
            tr_position_60=float(data["tr_position_60"]),
            market_cycle_hint=str(data["market_cycle_hint"]),
            swings=[SwingPivot.from_dict(item) for item in data.get("swings", [])],
            key_levels=[
                StructuralLevel.from_dict(item) for item in data.get("key_levels", [])
            ],
            pattern_hints=[
                PatternHint.from_dict(item) for item in data.get("pattern_hints", [])
            ],
            prefilter_passed=bool(data["prefilter_passed"]),
            prefilter_reasons=list(data.get("prefilter_reasons", [])),
            prefilter_score=float(data.get("prefilter_score", 0.0)),
            metadata=SymbolMetadata.from_dict(data.get("metadata", {"symbol": data["symbol"]})),
            weekly_context=(
                dict(data["weekly_context"])
                if isinstance(data.get("weekly_context"), Mapping)
                else None
            ),
            mtf_alignment=str(data.get("mtf_alignment", "unknown")),
            signal_body_ratio=float(data.get("signal_body_ratio", 0.0)),
            signal_close_pos=float(data.get("signal_close_pos", 0.5)),
            volume_ratio_20=float(data.get("volume_ratio_20", 1.0)),
            ema20_distance_atr=float(data.get("ema20_distance_atr", 0.0)),
        )


@dataclass(frozen=True)
class VisionReview:
    """Structured multimodal AI (or baseline heuristic) visual chart assessment."""

    symbol: str
    as_of_date: str
    label_source: str
    reviewer_id: str
    chart_sha256: str
    market_cycle: str
    direction: str
    primary_pattern: str
    internal_label: str = "none"
    secondary_context: str = ""
    order_branch: str = "stop_confirmation"
    a_leg_quality: str = "unknown"
    b_leg_class: str = "unknown"
    signal_bar_offset: int = 0
    stop_zone_hint: float | None = None
    obstacle_zone_hint: float | None = None
    confidence: float = 0.5
    visual_evidence: str = ""
    competing_hypothesis: str = ""
    invalidation_condition: str = ""
    brooks_comparison: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VisionReview":
        return cls(
            symbol=str(data["symbol"]).strip().upper(),
            as_of_date=str(data["as_of_date"]).strip(),
            label_source=str(data["label_source"]).strip(),
            reviewer_id=str(data["reviewer_id"]).strip(),
            chart_sha256=str(data.get("chart_sha256", "")).strip().lower(),
            market_cycle=str(data.get("market_cycle", "unknown")).strip(),
            direction=str(data.get("direction", "no_valid_direction")).strip().lower(),
            primary_pattern=str(data.get("primary_pattern", "NONE")).strip().upper(),
            internal_label=str(data.get("internal_label", "none")).strip(),
            secondary_context=str(data.get("secondary_context", "")).strip(),
            order_branch=str(data.get("order_branch", "stop_confirmation")).strip().lower(),
            a_leg_quality=str(data.get("a_leg_quality", "unknown")).strip().lower(),
            b_leg_class=str(data.get("b_leg_class", "unknown")).strip().lower(),
            signal_bar_offset=int(data.get("signal_bar_offset", 0)),
            stop_zone_hint=(
                float(data["stop_zone_hint"])
                if data.get("stop_zone_hint") not in (None, "")
                else None
            ),
            obstacle_zone_hint=(
                float(data["obstacle_zone_hint"])
                if data.get("obstacle_zone_hint") not in (None, "")
                else None
            ),
            confidence=float(data.get("confidence", 0.5)),
            visual_evidence=str(data.get("visual_evidence", "")).strip(),
            competing_hypothesis=str(data.get("competing_hypothesis", "")).strip(),
            invalidation_condition=str(data.get("invalidation_condition", "")).strip(),
            brooks_comparison=str(data.get("brooks_comparison", "")).strip(),
            notes=str(data.get("notes", "")).strip(),
        )


@dataclass(frozen=True)
class SnappedGeometry:
    """Exact OHLC-bound trade geometry computed programmatically."""

    entry_trigger: float | None
    entry_reference: float
    structural_stop: float
    first_obstacle: float
    first_obstacle_label: str
    target_price: float
    risk_per_unit: float
    pre_entry_space_R: float
    space_status: str
    rough_R_R: float
    meta_confluence: str
    meta_zone: str
    meta_components: list[str]
    snap_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SnappedGeometry":
        return cls(
            entry_trigger=(
                float(data["entry_trigger"])
                if data.get("entry_trigger") not in (None, "")
                else None
            ),
            entry_reference=float(data["entry_reference"]),
            structural_stop=float(data["structural_stop"]),
            first_obstacle=float(data["first_obstacle"]),
            first_obstacle_label=str(data.get("first_obstacle_label", "")),
            target_price=float(data["target_price"]),
            risk_per_unit=float(data["risk_per_unit"]),
            pre_entry_space_R=float(data["pre_entry_space_R"]),
            space_status=str(data["space_status"]),
            rough_R_R=float(data["rough_R_R"]),
            meta_confluence=str(data.get("meta_confluence", "absent")),
            meta_zone=str(data.get("meta_zone", "")),
            meta_components=list(data.get("meta_components", [])),
            snap_notes=list(data.get("snap_notes", [])),
        )


@dataclass(frozen=True)
class ScreenedCandidate:
    """Final per-symbol selection output combining quant, vision, and snapped OHLC geometry."""

    sample_id: str
    symbol: str
    as_of_date: str
    lineage_id: str
    decision: str
    decision_reasons: list[str]
    rank_score: float
    h_l_ema_slope_gate: str
    quant: QuantSnapshot
    review: VisionReview
    geometry: SnappedGeometry | None
    review_chart_path: str = ""
    annotated_chart_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "symbol": self.symbol,
            "as_of_date": self.as_of_date,
            "lineage_id": self.lineage_id,
            "decision": self.decision,
            "decision_reasons": list(self.decision_reasons),
            "rank_score": self.rank_score,
            "h_l_ema_slope_gate": self.h_l_ema_slope_gate,
            "quant": self.quant.to_dict(),
            "review": self.review.to_dict(),
            "geometry": self.geometry.to_dict() if self.geometry is not None else None,
            "review_chart_path": self.review_chart_path,
            "annotated_chart_path": self.annotated_chart_path,
        }


@dataclass(frozen=True)
class AiReplayContract:
    """Pre-entry frozen contract for the independent AI/automated replay adapter."""

    sample_id: str
    symbol: str
    decision_date: str
    direction: str
    primary_pattern: str
    internal_label: str
    market_cycle: str
    order_branch: str
    entry_trigger: float | None
    structural_stop: float
    first_obstacle: float
    target_price: float
    max_hold_bars: int
    gap_policy: str
    label_source: str
    reviewer_id: str
    daily_context_window: str
    event_context: str
    lineage_id: str
    daily_ema20_slope: str = "unknown"
    daily_ema50_slope: str = "unknown"
    h_l_ema_slope_gate: str = "not_applicable"
    meta_confluence: str = "absent"
    meta_zone: str = ""
    meta_components: str = ""
    pre_entry_space_R: float | None = None
    space_status: str = "unknown"
    chart_sha256: str = ""
    confidence: float = 0.5

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
