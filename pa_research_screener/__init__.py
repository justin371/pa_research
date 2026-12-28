"""Hybrid Al Brooks Price Action pattern recognition, stock screener, and AI replay adapter."""

from pa_research_screener.data_loader import (
    load_metadata_csv,
    load_ohlcv_universe,
    resolve_as_of_date,
    slice_as_of,
)
from pa_research_screener.geometry import snap_trade_geometry
from pa_research_screener.models import (
    AiReplayContract,
    PatternHint,
    QuantSnapshot,
    SCREENER_VERSION,
    ScreenedCandidate,
    SnappedGeometry,
    VisionReview,
)
from pa_research_screener.prefilter import PrefilterConfig, analyze_symbol_as_of, run_prefilter
from pa_research_screener.replay_adapter import (
    AiReplayValidationError,
    build_ai_replay_summary,
    load_ai_replay_contracts,
    replay_ai_contract,
    replay_ai_contracts,
)
from pa_research_screener.reporter import export_selection_bundle
from pa_research_screener.selector import SelectionConfig, select_candidates
from pa_research_screener.vision_protocol import (
    VISION_REVIEW_SCHEMA,
    build_vision_packet,
    load_vision_reviews,
    run_heuristic_baseline_reviewer,
    validate_vision_review,
)
from pa_research_screener.web_pipeline import (
    WEB_REVIEW_SCHEMA,
    WebChartReview,
    WebGeometrySummary,
    WebScreenedCandidate,
    WebSelectionConfig,
    build_chart_url,
    build_web_capture_plan,
    export_web_selection_bundle,
    load_web_reviews,
    select_web_candidates,
    validate_web_review,
)

__all__ = [
    "AiReplayContract",
    "AiReplayValidationError",
    "PatternHint",
    "PrefilterConfig",
    "QuantSnapshot",
    "SCREENER_VERSION",
    "ScreenedCandidate",
    "SelectionConfig",
    "SnappedGeometry",
    "VISION_REVIEW_SCHEMA",
    "VisionReview",
    "WEB_REVIEW_SCHEMA",
    "WebChartReview",
    "WebGeometrySummary",
    "WebScreenedCandidate",
    "WebSelectionConfig",
    "analyze_symbol_as_of",
    "build_ai_replay_summary",
    "build_chart_url",
    "build_vision_packet",
    "build_web_capture_plan",
    "export_selection_bundle",
    "export_web_selection_bundle",
    "load_ai_replay_contracts",
    "load_metadata_csv",
    "load_ohlcv_universe",
    "load_vision_reviews",
    "load_web_reviews",
    "replay_ai_contract",
    "replay_ai_contracts",
    "resolve_as_of_date",
    "run_heuristic_baseline_reviewer",
    "run_prefilter",
    "select_candidates",
    "select_web_candidates",
    "slice_as_of",
    "snap_trade_geometry",
    "validate_vision_review",
    "validate_web_review",
]
