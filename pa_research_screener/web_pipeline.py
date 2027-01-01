"""CSV-free online chart (TradingView/web) capture planning, validation, selection, and reporting."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from pa_research_backtest._fs import sha256_file
from pa_research_screener.market_context import alignment_for_direction
from pa_research_screener.models import (
    H_L_LABELS,
    MARKET_CYCLES,
    SCREENER_VERSION,
    SUPPORTED_A_LEG_QUALITY,
    SUPPORTED_AI_LABEL_SOURCES,
    SUPPORTED_B_LEG_CLASS,
    SUPPORTED_DIRECTIONS,
    SUPPORTED_EMA_SLOPES,
    SUPPORTED_INTERNAL_LABELS,
    SUPPORTED_ORDER_BRANCHES,
    SUPPORTED_PRIMARY_PATTERNS,
)
from pa_research_screener.patterns_registry import PATTERN_SPECS, match_brooks_examples


ONLINE_CHART_URLS: dict[str, str] = {
    "tradingview": "https://www.tradingview.com/chart/?symbol={symbol}",
    "finviz": "https://finviz.com/quote.ashx?t={symbol}",
    "stockcharts": "https://stockcharts.com/h-sc/ui?s={symbol}",
    "yahoo": "https://finance.yahoo.com/chart/{symbol}",
}

ONLINE_SCREENER_URLS: dict[str, str] = {
    "tradingview": "https://www.tradingview.com/screener/",
    "finviz": "https://finviz.com/screener.ashx",
}

SUPPORTED_PRICE_PRECISIONS = ("ohlc_legend_exact", "axis_zone_estimate", "unavailable")


def build_chart_url(symbol: str, site: str = "tradingview") -> str:
    clean = symbol.strip().upper()
    template = ONLINE_CHART_URLS.get(site.strip().lower())
    if template is None:
        return ""
    return template.format(symbol=clean)


@dataclass(frozen=True)
class WebChartReview:
    """Structured Al Brooks assessment from a live online chart (no local CSV required)."""

    symbol: str
    as_of_date: str
    source_site: str
    chart_url: str
    captured_at: str
    label_source: str
    reviewer_id: str
    market_cycle: str
    direction: str
    primary_pattern: str
    internal_label: str = "none"
    secondary_context: str = ""
    timeframe: str = "Daily"
    chart_image_paths: list[str] = field(default_factory=list)
    chart_sha256: str = ""
    daily_context_window: str = ">=2y"
    ema20_slope: str = "unknown"
    ema50_slope: str = "unknown"
    ema200_position: str = "unknown"
    avg_20d_dollar_volume_usd: float | None = None
    market_cap_usd: float | None = None
    earnings_within_3_sessions: str = "unknown"
    event_context: str = "event_context_pending"
    market_state: str = "unknown"
    weekly_trend: str = "unknown"
    mtf_alignment: str = "unknown"
    order_branch: str = "stop_confirmation"
    a_leg_quality: str = "unknown"
    b_leg_class: str = "unknown"
    lineage_id: str = ""
    price_precision: str = "axis_zone_estimate"
    entry_price: float | None = None
    structural_stop: float | None = None
    first_obstacle: float | None = None
    first_obstacle_label: str = ""
    target_price: float | None = None
    meta_components: list[str] = field(default_factory=list)
    confidence: float = 0.5
    visual_evidence: str = ""
    competing_hypothesis: str = ""
    invalidation_condition: str = ""
    brooks_comparison: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WebChartReview":
        def _opt_float(key: str) -> float | None:
            val = data.get(key)
            if val in (None, ""):
                return None
            return float(val)

        symbol = str(data.get("symbol", "")).strip().upper()
        site = str(data.get("source_site", "tradingview")).strip().lower()
        chart_url = str(data.get("chart_url", "")).strip() or build_chart_url(symbol, site)
        raw_imgs = data.get("chart_image_paths", [])
        if isinstance(raw_imgs, str):
            raw_imgs = [raw_imgs] if raw_imgs.strip() else []
        raw_meta = data.get("meta_components", [])
        if isinstance(raw_meta, str):
            raw_meta = [item.strip() for item in raw_meta.split(",") if item.strip()]

        return cls(
            symbol=symbol,
            as_of_date=str(data.get("as_of_date", "")).strip(),
            source_site=site,
            chart_url=chart_url,
            captured_at=str(data.get("captured_at", "")).strip(),
            label_source=str(data.get("label_source", "ai_visual_review")).strip(),
            reviewer_id=str(data.get("reviewer_id", "")).strip(),
            market_cycle=str(data.get("market_cycle", "unknown")).strip(),
            direction=str(data.get("direction", "no_valid_direction")).strip().lower(),
            primary_pattern=str(data.get("primary_pattern", "NONE")).strip().upper(),
            internal_label=str(data.get("internal_label", "none")).strip(),
            secondary_context=str(data.get("secondary_context", "")).strip(),
            timeframe=str(data.get("timeframe", "Daily")).strip(),
            chart_image_paths=[str(p).strip() for p in raw_imgs if str(p).strip()],
            chart_sha256=str(data.get("chart_sha256", "")).strip().lower(),
            daily_context_window=str(data.get("daily_context_window", ">=2y")).strip(),
            ema20_slope=str(data.get("ema20_slope", "unknown")).strip().lower(),
            ema50_slope=str(data.get("ema50_slope", "unknown")).strip().lower(),
            ema200_position=str(data.get("ema200_position", "unknown")).strip().lower(),
            avg_20d_dollar_volume_usd=_opt_float("avg_20d_dollar_volume_usd"),
            market_cap_usd=_opt_float("market_cap_usd"),
            earnings_within_3_sessions=str(
                data.get("earnings_within_3_sessions", "unknown")
            ).strip().lower(),
            event_context=str(data.get("event_context", "event_context_pending")).strip(),
            market_state=str(data.get("market_state", "unknown")).strip().lower(),
            weekly_trend=str(data.get("weekly_trend", "unknown")).strip().lower(),
            mtf_alignment=str(data.get("mtf_alignment", "unknown")).strip().lower(),
            order_branch=str(data.get("order_branch", "stop_confirmation")).strip().lower(),
            a_leg_quality=str(data.get("a_leg_quality", "unknown")).strip().lower(),
            b_leg_class=str(data.get("b_leg_class", "unknown")).strip().lower(),
            lineage_id=str(data.get("lineage_id", "")).strip(),
            price_precision=str(data.get("price_precision", "axis_zone_estimate")).strip().lower(),
            entry_price=_opt_float("entry_price"),
            structural_stop=_opt_float("structural_stop"),
            first_obstacle=_opt_float("first_obstacle"),
            first_obstacle_label=str(data.get("first_obstacle_label", "")).strip(),
            target_price=_opt_float("target_price"),
            meta_components=[str(c).strip() for c in raw_meta if str(c).strip()],
            confidence=float(data.get("confidence", 0.5)),
            visual_evidence=str(data.get("visual_evidence", "")).strip(),
            competing_hypothesis=str(data.get("competing_hypothesis", "")).strip(),
            invalidation_condition=str(data.get("invalidation_condition", "")).strip(),
            brooks_comparison=str(data.get("brooks_comparison", "")).strip(),
            notes=str(data.get("notes", "")).strip(),
        )


@dataclass(frozen=True)
class WebGeometrySummary:
    """Computed risk/space metrics from online chart OHLC legend or axis zone levels."""

    price_precision: str
    entry_price: float
    structural_stop: float
    first_obstacle: float
    first_obstacle_label: str
    target_price: float
    risk_per_unit: float
    pre_entry_space_R: float
    space_status: str
    rough_R_R: float
    meta_confluence: str
    meta_components: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WebScreenedCandidate:
    """Final CSV-free online-chart stock selection result."""

    sample_id: str
    symbol: str
    as_of_date: str
    lineage_id: str
    decision: str
    decision_reasons: list[str]
    rank_score: float
    h_l_ema_slope_gate: str
    review: WebChartReview
    geometry: WebGeometrySummary | None
    brooks_examples: list[dict[str, Any]] = field(default_factory=list)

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
            "review": self.review.to_dict(),
            "geometry": self.geometry.to_dict() if self.geometry is not None else None,
            "brooks_examples": list(self.brooks_examples),
        }


@dataclass(frozen=True)
class WebSelectionConfig:
    top_k: int = 5
    min_space_r: float = 1.0
    min_confidence: float = 0.45
    min_avg_20d_dollar_volume_usd: float = 50_000_000.0
    enforce_liquidity_if_present: bool = True
    enforce_hl_ema_gate: bool = True
    block_counter_weekly_mtf: bool = True
    block_counter_market_regime: bool = True
    enabled_patterns: tuple[str, ...] | None = None
    require_two_year_for_actionable: bool = False
    default_rr_target: float = 2.0
    max_hold_bars: int = 15
    risk_per_trade_pct: float = 0.01
    account_equity_usd: float = 100_000.0


WEB_REVIEW_SCHEMA: dict[str, Any] = {
    "description": "CSV-free online chart visual review schema (web_reviews.json).",
    "top_level_key": "reviews",
    "required_per_review": [
        "symbol",
        "as_of_date",
        "source_site",
        "chart_url",
        "captured_at",
        "label_source",
        "reviewer_id",
        "chart_image_paths",
        "market_cycle",
        "direction",
        "primary_pattern",
        "internal_label",
        "order_branch",
        "price_precision",
        "confidence",
        "visual_evidence",
        "competing_hypothesis",
        "invalidation_condition",
    ],
    "enums": {
        "label_source": list(SUPPORTED_AI_LABEL_SOURCES),
        "market_cycle": list(MARKET_CYCLES),
        "direction": list(SUPPORTED_DIRECTIONS),
        "primary_pattern": list(SUPPORTED_PRIMARY_PATTERNS),
        "internal_label": list(SUPPORTED_INTERNAL_LABELS),
        "order_branch": list(SUPPORTED_ORDER_BRANCHES),
        "price_precision": list(SUPPORTED_PRICE_PRECISIONS),
        "ema_slope": list(SUPPORTED_EMA_SLOPES),
    },
    "rules": [
        "No local CSV is required; charts come directly from online sites (e.g., TradingView).",
        "Always inspect the actual captured chart image(s) before making visual claims.",
        "Use price_precision='ohlc_legend_exact' only when exact OHLC values were read from the site's bar legend; otherwise use 'axis_zone_estimate'.",
        "Never set label_source='human_chart_review'.",
    ],
}


def build_web_capture_plan(
    *,
    symbols: Sequence[str],
    site: str = "tradingview",
    as_of_date: str = "",
    screener_criteria: str = "",
) -> dict[str, Any]:
    """Build a zero-CSV online capture plan for browser-driven TradingView chart inspection."""
    clean_site = site.strip().lower()
    targets = []
    for sym in symbols:
        s = sym.strip().upper()
        if not s:
            continue
        targets.append(
            {
                "symbol": s,
                "source_site": clean_site,
                "chart_url": build_chart_url(s, clean_site),
                "recommended_views": [
                    "Daily 2-year context (EMA20/50/200 + Volume)",
                    "Daily local 3-6 month zoom (inspect A/B/C, signal bar, OHLC legend)",
                ],
            }
        )
    phase1_checklists = {
        spec.code: {
            "name_zh": spec.name_zh,
            "doc_path": spec.doc_path,
            "checklist": list(spec.vision_checklist),
        }
        for spec in PATTERN_SPECS
        if spec.phase == 1
    }
    return {
        "screener_version": SCREENER_VERSION,
        "mode": "online_web_chart_no_csv",
        "source_site": clean_site,
        "screener_url": ONLINE_SCREENER_URLS.get(clean_site, ""),
        "screener_criteria": screener_criteria or "US stocks, 20d avg dollar volume >= $50M, market cap $3B-$100B",
        "as_of_date": as_of_date,
        "target_count": len(targets),
        "targets": targets,
        "pattern_checklists": phase1_checklists,
        "response_schema": WEB_REVIEW_SCHEMA,
    }


def validate_web_review(
    review: WebChartReview,
    *,
    require_screenshot_path: bool = True,
) -> list[str]:
    """Validate provenance, enums, screenshot evidence, and directional price consistency."""
    errors: list[str] = []
    if not review.symbol:
        errors.append("symbol is required")
    if not review.as_of_date:
        errors.append("as_of_date is required")
    if not review.source_site:
        errors.append("source_site is required")
    if not review.chart_url:
        errors.append("chart_url is required")
    if review.label_source == "human_chart_review":
        errors.append("label_source='human_chart_review' is forbidden in AI/web reviews")
    elif review.label_source not in SUPPORTED_AI_LABEL_SOURCES:
        errors.append(
            f"label_source must be one of {list(SUPPORTED_AI_LABEL_SOURCES)}, got {review.label_source!r}"
        )
    if not review.reviewer_id:
        errors.append("reviewer_id is required")
    if require_screenshot_path and review.label_source == "ai_visual_review" and not review.chart_image_paths:
        errors.append("ai_visual_review must reference at least one captured chart_image_paths entry")
    if review.market_cycle not in MARKET_CYCLES:
        errors.append(f"unsupported market_cycle: {review.market_cycle!r}")
    if review.direction not in SUPPORTED_DIRECTIONS:
        errors.append(f"unsupported direction: {review.direction!r}")
    if review.primary_pattern not in SUPPORTED_PRIMARY_PATTERNS:
        errors.append(f"unsupported primary_pattern: {review.primary_pattern!r}")
    if review.internal_label not in SUPPORTED_INTERNAL_LABELS:
        errors.append(f"unsupported internal_label: {review.internal_label!r}")
    if review.order_branch not in SUPPORTED_ORDER_BRANCHES:
        errors.append(f"unsupported order_branch: {review.order_branch!r}")
    if review.a_leg_quality not in SUPPORTED_A_LEG_QUALITY:
        errors.append(f"unsupported a_leg_quality: {review.a_leg_quality!r}")
    if review.b_leg_class not in SUPPORTED_B_LEG_CLASS:
        errors.append(f"unsupported b_leg_class: {review.b_leg_class!r}")
    if review.ema20_slope not in SUPPORTED_EMA_SLOPES:
        errors.append(f"unsupported ema20_slope: {review.ema20_slope!r}")
    if review.ema50_slope not in SUPPORTED_EMA_SLOPES:
        errors.append(f"unsupported ema50_slope: {review.ema50_slope!r}")
    if review.price_precision not in SUPPORTED_PRICE_PRECISIONS:
        errors.append(f"unsupported price_precision: {review.price_precision!r}")
    if not math.isfinite(review.confidence) or not (0.0 <= review.confidence <= 1.0):
        errors.append(f"confidence must be finite in [0, 1], got {review.confidence!r}")

    if review.primary_pattern != "NONE" and review.direction != "no_valid_direction":
        if not review.visual_evidence:
            errors.append("visual_evidence is required for non-NONE patterns")
        if not review.competing_hypothesis:
            errors.append("competing_hypothesis is required for non-NONE patterns")
        if not review.invalidation_condition:
            errors.append("invalidation_condition is required for non-NONE patterns")

    for name, val in (
        ("entry_price", review.entry_price),
        ("structural_stop", review.structural_stop),
        ("first_obstacle", review.first_obstacle),
        ("target_price", review.target_price),
    ):
        if val is not None and (not math.isfinite(val) or val <= 0):
            errors.append(f"{name} must be finite and positive")

    if (
        review.direction in {"long", "short"}
        and review.entry_price is not None
        and review.structural_stop is not None
    ):
        if review.direction == "long" and review.structural_stop >= review.entry_price:
            errors.append("long structural_stop must be below entry_price")
        if review.direction == "short" and review.structural_stop <= review.entry_price:
            errors.append("short structural_stop must be above entry_price")
    if (
        review.direction in {"long", "short"}
        and review.entry_price is not None
        and review.first_obstacle is not None
    ):
        if review.direction == "long" and review.first_obstacle <= review.entry_price:
            errors.append("long first_obstacle must be above entry_price")
        if review.direction == "short" and review.first_obstacle >= review.entry_price:
            errors.append("short first_obstacle must be below entry_price")
    return errors


def load_web_reviews(path: str | Path) -> list[WebChartReview]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("reviews")
    elif isinstance(raw, list):
        items = raw
    else:
        items = None
    if not isinstance(items, list):
        raise ValueError("web reviews JSON must be a list or an object with a 'reviews' list")

    base_dir = Path(path).resolve().parent
    reviews: list[WebChartReview] = []
    for item in items:
        rev = WebChartReview.from_dict(item)
        # Auto-compute chart_sha256 from first existing screenshot if omitted.
        if not rev.chart_sha256 and rev.chart_image_paths:
            first_path = Path(rev.chart_image_paths[0])
            resolved = first_path if first_path.is_absolute() else (base_dir / first_path)
            if resolved.is_file():
                rev = WebChartReview(**{**rev.to_dict(), "chart_sha256": sha256_file(resolved)})
        reviews.append(rev)
    return reviews


def _evaluate_web_hl_ema_gate(review: WebChartReview) -> str:
    if review.internal_label not in H_L_LABELS:
        return "not_applicable"
    if "unknown" in {review.ema20_slope, review.ema50_slope}:
        return "pending"
    if review.internal_label in {"H1", "H2"}:
        return "long_pass" if (review.ema20_slope == "up" and review.ema50_slope == "up") else "fail_flat_or_opposite"
    return "short_pass" if (review.ema20_slope == "down" and review.ema50_slope == "down") else "fail_flat_or_opposite"


def _compute_web_geometry(
    review: WebChartReview,
    *,
    default_rr_target: float = 2.0,
) -> WebGeometrySummary | None:
    if (
        review.primary_pattern == "NONE"
        or review.direction not in {"long", "short"}
        or review.order_branch == "observation_only"
        or review.entry_price is None
        or review.structural_stop is None
    ):
        return None
    is_long = review.direction == "long"
    risk = abs(review.entry_price - review.structural_stop)
    if risk <= 0:
        return None

    if review.first_obstacle is not None:
        first_obs = review.first_obstacle
        obs_label = review.first_obstacle_label or "online_chart_obstacle"
    else:
        first_obs = (
            review.entry_price + default_rr_target * risk
            if is_long
            else max(0.01, review.entry_price - default_rr_target * risk)
        )
        obs_label = "open_air_projection"

    space_r = round(
        ((first_obs - review.entry_price) / risk)
        if is_long
        else ((review.entry_price - first_obs) / risk),
        3,
    )
    space_status = "strict_ge_1R" if space_r >= 1.0 else ("borderline" if space_r > 0 else "blocked")

    if review.target_price is not None:
        target = review.target_price
    else:
        target = (
            max(first_obs, review.entry_price + default_rr_target * risk)
            if is_long
            else max(0.01, min(first_obs, review.entry_price - default_rr_target * risk))
        )
    rough_rr = round(
        ((target - review.entry_price) / risk) if is_long else ((review.entry_price - target) / risk),
        3,
    )
    unique_meta = sorted({c.strip() for c in review.meta_components if c.strip()})
    meta_status = "present" if len(unique_meta) >= 2 else "absent"

    return WebGeometrySummary(
        price_precision=review.price_precision,
        entry_price=round(review.entry_price, 4),
        structural_stop=round(review.structural_stop, 4),
        first_obstacle=round(first_obs, 4),
        first_obstacle_label=obs_label,
        target_price=round(target, 4),
        risk_per_unit=round(risk, 4),
        pre_entry_space_R=space_r,
        space_status=space_status,
        rough_R_R=rough_rr,
        meta_confluence=meta_status,
        meta_components=unique_meta,
    )


def select_web_candidates(
    reviews: Sequence[WebChartReview],
    *,
    repo_root: Path,
    config: WebSelectionConfig | None = None,
    market_state_override: str | None = None,
) -> tuple[list[WebScreenedCandidate], list[WebScreenedCandidate]]:
    """Apply Brooks hard gates, lineage deduplication, and Top-K ranking directly on web reviews."""
    cfg = config or WebSelectionConfig()
    evaluated: list[WebScreenedCandidate] = []
    allowed_patterns = (
        {p.strip().upper() for p in cfg.enabled_patterns if p.strip()}
        if cfg.enabled_patterns
        else None
    )

    for rev in reviews:
        sample_id = f"WEB-{rev.as_of_date.replace('-', '')}-{rev.symbol}-{rev.primary_pattern}"
        lineage = rev.lineage_id or f"{rev.symbol}:{rev.primary_pattern}:{rev.direction}:{rev.as_of_date}"
        hl_gate = _evaluate_web_hl_ema_gate(rev)
        geom = _compute_web_geometry(rev, default_rr_target=cfg.default_rr_target)
        examples = match_brooks_examples(rev.primary_pattern, repo_root, limit=2)

        effective_market_state = (
            rev.market_state
            if rev.market_state not in ("", "unknown")
            else (market_state_override or "unknown").strip().lower()
        )
        market_alignment = alignment_for_direction(effective_market_state, rev.direction)

        effective_mtf = rev.mtf_alignment
        if effective_mtf in ("", "unknown") and rev.weekly_trend in {"bull", "bear", "range"}:
            if rev.weekly_trend == "range":
                effective_mtf = "neutral"
            elif (rev.weekly_trend == "bull" and rev.direction == "long") or (
                rev.weekly_trend == "bear" and rev.direction == "short"
            ):
                effective_mtf = "aligned"
            elif rev.direction in {"long", "short"}:
                effective_mtf = "counter"

        reasons: list[str] = []
        decision = "actionable"

        if rev.primary_pattern == "NONE" or rev.direction == "no_valid_direction":
            decision = "rejected"
            reasons.append("no_valid_pattern_or_direction")
        elif allowed_patterns is not None and rev.primary_pattern not in allowed_patterns:
            decision = "rejected"
            reasons.append(f"pattern_not_in_profile:{rev.primary_pattern}")
        elif (
            cfg.enforce_liquidity_if_present
            and rev.avg_20d_dollar_volume_usd is not None
            and rev.avg_20d_dollar_volume_usd < cfg.min_avg_20d_dollar_volume_usd
        ):
            decision = "rejected"
            reasons.append(
                f"low_20d_dollar_volume:{rev.avg_20d_dollar_volume_usd:,.0f}<{cfg.min_avg_20d_dollar_volume_usd:,.0f}"
            )
        elif rev.earnings_within_3_sessions == "yes":
            decision = "valid_no_trade"
            reasons.append("earnings_within_3_sessions")

        if decision == "actionable":
            if rev.order_branch == "observation_only" or geom is None:
                decision = "observation_only"
                reasons.append("missing_entry_or_stop_geometry_or_observation_only")
            if cfg.enforce_hl_ema_gate and hl_gate in {"fail_flat_or_opposite", "pending"}:
                decision = "observation_only"
                reasons.append(f"h_l_ema_slope_gate:{hl_gate}")
            if cfg.require_two_year_for_actionable and rev.daily_context_window != ">=2y":
                decision = "observation_only"
                reasons.append(f"context_window:{rev.daily_context_window}")
            if rev.confidence < cfg.min_confidence:
                decision = "observation_only"
                reasons.append(f"confidence_below_min:{rev.confidence:.2f}<{cfg.min_confidence:.2f}")

        if decision == "actionable" and cfg.block_counter_weekly_mtf and effective_mtf == "counter":
            decision = "valid_no_trade"
            reasons.append("counter_weekly_mtf")

        if decision == "actionable" and cfg.block_counter_market_regime and market_alignment == "counter":
            decision = "valid_no_trade"
            reasons.append(f"counter_market_regime:{effective_market_state}")

        if decision == "actionable" and geom is not None:
            if geom.pre_entry_space_R < cfg.min_space_r:
                decision = "valid_no_trade"
                reasons.append(
                    f"insufficient_space_to_first_obstacle:{geom.pre_entry_space_R:.2f}R<{cfg.min_space_r:.2f}R"
                )

        if decision == "actionable":
            reasons.append("all_hard_gates_passed")

        score = rev.confidence * 0.50
        if geom is not None and geom.pre_entry_space_R > 0:
            score += min(geom.pre_entry_space_R, 3.0) / 3.0 * 0.20
        if geom is not None and geom.meta_confluence == "present":
            score += 0.09
        if rev.daily_context_window == ">=2y":
            score += 0.05
        if rev.a_leg_quality == "strong":
            score += 0.05
        if rev.b_leg_class == "controlled":
            score += 0.05
        if effective_mtf == "aligned":
            score += 0.03
        if market_alignment == "aligned":
            score += 0.03
        rank_score = round(min(1.0, score), 4)

        evaluated.append(
            WebScreenedCandidate(
                sample_id=sample_id,
                symbol=rev.symbol,
                as_of_date=rev.as_of_date,
                lineage_id=lineage,
                decision=decision,
                decision_reasons=reasons,
                rank_score=rank_score,
                h_l_ema_slope_gate=hl_gate,
                review=rev,
                geometry=geom,
                brooks_examples=examples,
            )
        )

    prio = {"actionable": 0, "valid_no_trade": 1, "observation_only": 2, "rejected": 3}
    evaluated.sort(key=lambda c: (prio.get(c.decision, 9), -c.rank_score, c.symbol))

    selected: list[WebScreenedCandidate] = []
    seen_lineages: set[str] = set()
    final_all: list[WebScreenedCandidate] = []
    for cand in evaluated:
        if cand.decision == "actionable":
            key = cand.lineage_id.casefold()
            if key in seen_lineages:
                final_all.append(
                    WebScreenedCandidate(
                        **{
                            **cand.__dict__,
                            "decision": "observation_only",
                            "decision_reasons": [*cand.decision_reasons, "duplicate_lineage_suppressed"],
                        }
                    )
                )
                continue
            seen_lineages.add(key)
            if len(selected) < cfg.top_k:
                selected.append(cand)
                final_all.append(cand)
            else:
                final_all.append(
                    WebScreenedCandidate(
                        **{
                            **cand.__dict__,
                            "decision": "observation_only",
                            "decision_reasons": [*cand.decision_reasons, f"ranked_below_top_{cfg.top_k}"],
                        }
                    )
                )
        else:
            final_all.append(cand)

    return selected, final_all


def export_web_selection_bundle(
    *,
    as_of_date: str,
    selected: Sequence[WebScreenedCandidate],
    all_evaluated: Sequence[WebScreenedCandidate],
    output_dir: str | Path,
) -> dict[str, Any]:
    """Export candidates.json and selection_report.md for CSV-free online chart screening."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    counts = {
        "total_evaluated": len(all_evaluated),
        "actionable": len(selected),
        "valid_no_trade": sum(1 for c in all_evaluated if c.decision == "valid_no_trade"),
        "observation_only": sum(1 for c in all_evaluated if c.decision == "observation_only"),
        "rejected": sum(1 for c in all_evaluated if c.decision == "rejected"),
    }

    cand_json = out_root / "candidates.json"
    cand_json.write_text(
        json.dumps(
            {
                "screener_version": SCREENER_VERSION,
                "mode": "online_web_chart_no_csv",
                "as_of_date": as_of_date,
                "summary_counts": counts,
                "selected": [c.to_dict() for c in selected],
                "all_evaluated": [c.to_dict() for c in all_evaluated],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    lines: list[str] = [
        f"# Al Brooks PA 在线看图选股报告（{as_of_date}）",
        "",
        "> 来源模式：纯在线图表视觉评审（TradingView 等，无本地 CSV）；仅用于研究分析，不构成交易授权；主观置信度不等于统计胜率。",
        "",
        "## 1. 批次摘要",
        "",
        f"- **评估总数**：`{counts['total_evaluated']}` | **入选 (`actionable`)**：`{counts['actionable']}` | "
        f"**`valid_no_trade`**：`{counts['valid_no_trade']}` | **`observation_only`**：`{counts['observation_only']}` | **`rejected`**：`{counts['rejected']}`",
        "",
        "## 2. 精选候选总表（Top Actionable）",
        "",
    ]
    if not selected:
        lines.append("本次无同时通过全部硬闸门的标的（宁缺毋滥，不凑数）。")
        lines.append("")
    else:
        lines.append(
            "| Rank | Symbol | Pattern | Label | Dir | Cycle | Entry | Stop | 1st Obstacle | Space (R) | Precision | Score | Chart |"
        )
        lines.append(
            "| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | --- |"
        )
        for idx, c in enumerate(selected, start=1):
            g = c.geometry
            e_s = f"{g.entry_price:.2f}" if g else "n/a"
            st_s = f"{g.structural_stop:.2f}" if g else "n/a"
            ob_s = f"{g.first_obstacle:.2f}" if g else "n/a"
            sp_s = f"{g.pre_entry_space_R:.2f}R" if g else "n/a"
            pr_s = g.price_precision if g else "n/a"
            lines.append(
                f"| {idx} | **{c.symbol}** | `{c.review.primary_pattern}` | `{c.review.internal_label}` | "
                f"`{c.review.direction}` | `{c.review.market_cycle}` | {e_s} | {st_s} | {ob_s} | {sp_s} | "
                f"`{pr_s}` | {c.rank_score:.3f} | [{c.review.source_site}]({c.review.chart_url}) |"
            )
        lines.append("")
        lines.append("## 3. 逐票在线看图 Brooks 判读")
        lines.append("")
        for idx, c in enumerate(selected, start=1):
            g = c.geometry
            lines.append(
                f"### {idx}. {c.symbol} — `{c.review.primary_pattern}` ({c.review.internal_label} / {c.review.direction})"
            )
            lines.append("")
            lines.append(
                f"- **在线来源**：[{c.review.chart_url}]({c.review.chart_url}) | **周期**：`{c.review.timeframe}` | "
                f"**背景窗口**：`{c.review.daily_context_window}` | **截屏时间**：`{c.review.captured_at}`"
            )
            lines.append(
                f"- **市场周期与均线**：`{c.review.market_cycle}`；EMA20/50 斜率 `{c.review.ema20_slope}/{c.review.ema50_slope}`；H/L EMA 闸门 `{c.h_l_ema_slope_gate}`"
            )
            if g is not None:
                lines.append(
                    f"- **风控几何（`{g.price_precision}`）**：入场 `{g.entry_price:.2f}` (`{c.review.order_branch}`)，"
                    f"止损 `{g.structural_stop:.2f}` (1R=`{g.risk_per_unit:.2f}`)，"
                    f"首障碍 `{g.first_obstacle:.2f}` (`{g.first_obstacle_label}`, 空间 `{g.pre_entry_space_R:.2f}R` / `{g.space_status}`)，"
                    f"目标 `{g.target_price:.2f}` (`{g.rough_R_R:.2f}R`)"
                )
            lines.append(f"- **视觉证据**：{c.review.visual_evidence}")
            lines.append(f"- **竞争解释（反证）**：{c.review.competing_hypothesis}")
            lines.append(f"- **失效条件**：{c.review.invalidation_condition}")
            if c.review.brooks_comparison:
                lines.append(f"- **Brooks 参考例对比**：{c.review.brooks_comparison}")
            if c.review.chart_image_paths:
                lines.append(f"- **复核截图**：`{', '.join(c.review.chart_image_paths)}`")
            lines.append("")

    non_act = [c for c in all_evaluated if c.decision != "actionable"]
    if non_act:
        lines.append("## 4. 未入选标的审计")
        lines.append("")
        lines.append("| Symbol | Pattern | Dir | Decision | Space (R) | Reasons |")
        lines.append("| --- | --- | --- | --- | ---: | --- |")
        for c in non_act:
            sp = f"{c.geometry.pre_entry_space_R:.2f}R" if c.geometry else "n/a"
            lines.append(
                f"| {c.symbol} | `{c.review.primary_pattern}` | `{c.review.direction}` | "
                f"`{c.decision}` | {sp} | {'; '.join(c.decision_reasons)} |"
            )
        lines.append("")

    report_md = out_root / "selection_report.md"
    report_md.write_text("\n".join(lines), encoding="utf-8")

    return {
        "output_dir": str(out_root),
        "candidates_json": str(cand_json),
        "selection_report_md": str(report_md),
        "summary_counts": counts,
    }
