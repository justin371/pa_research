"""Frozen contract schema, parsing, validation, and CSV loaders."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from pathlib import Path
import re
from typing import Any, Mapping

import numpy as np
import pandas as pd


ENGINE_VERSION = "0.3.15"
SUPPORTED_DIRECTIONS = {"long", "short"}
SUPPORTED_PATTERNS = {"ABC_CONT", "BOP", "H1_L1", "H2_L2", "H3_L3", "RFB", "MTR", "other"}
SUPPORTED_LABELS = {"H1", "H2", "L1", "L2", "H3", "L3", "none", "pending"}
H_L_LABELS = {"H1", "H2", "L1", "L2"}
THIRD_PUSH_LABELS = {"H3", "L3"}
SUPPORTED_EMA_SLOPES = {"up", "flat", "down", "unknown"}
SUPPORTED_SPACE_STATUSES = {
    "strict_ge_1R",
    "borderline_ge_1R",
    "clearly_positive",
    "borderline",
    "blocked",
    "unknown",
}
SUPPORTED_H_L_EMA_GATES = {
    "long_pass",
    "short_pass",
    "fail_flat_or_opposite",
    "pending",
    "not_applicable",
}
SUPPORTED_META_CONFLUENCE = {"present", "absent", "unknown"}
SUPPORTED_ORDER_BRANCHES = {"stop_confirmation", "limit_retest", "market_close"}
SUPPORTED_GAP_POLICIES = {"accept_open", "skip", "flag_only", "not_applicable"}
TRADE_RESULTS = {"win", "loss", "scratch"}
COMPLETED_PATH_RESULTS = {"target-reached", "first-obstacle-reached", "invalidated", "time_exit"}

REQUIRED_CONTRACT_COLUMNS = {
    "sample_id",
    "symbol",
    "decision_date",
    "direction",
    "primary_pattern",
    "internal_label",
    "order_branch",
    "entry_trigger",
    "structural_stop",
    "first_obstacle",
    "target_price",
    "max_hold_bars",
    "gap_policy",
    "label_source",
    "daily_context_window",
    "major_high_low_review",
    "ema20_50_200_review",
    "event_context",
    "contract_frozen",
    "lineage_id",
}

PRICE_COLUMNS = {"Date", "Open", "High", "Low", "Close", "Volume", "Symbol"}
PRICE_COLUMN_ALIASES = {
    "date": "Date",
    "datetime": "Date",
    "timestamp": "Date",
    "open": "Open",
    "high": "High",
    "low": "Low",
    "close": "Close",
    "volume": "Volume",
    "symbol": "Symbol",
    "ticker": "Symbol",
}

_SPACE_STATUS_BY_LOWER = {status.lower(): status for status in SUPPORTED_SPACE_STATUSES}
_STRICT_SPACE_STATUSES = {"strict_ge_1R", "clearly_positive", "borderline_ge_1R"}
_CLEARANCE_PATTERN = re.compile(
    r"(?:ordinary_non_event|earnings_filter_passed(?:_reaudit)?|"
    r"no_event_inside_a_b_or_10bar_horizon|outside_10bar_horizon|"
    r"outside_a_b_and_10bar_horizon|setup_window_no_known_event)(?:=true)?"
)
_CLEARANCE_MARKERS = (
    "ordinary_non_event",
    "earnings_filter_passed",
    "no_event_inside",
    "outside_10bar_horizon",
    "outside_a_b_and_10bar_horizon",
    "setup_window_no_known_event",
)
_UNVERIFIED_EVENT_RE = re.compile(
    r"historical_event_filter_not_verified|event_context_pending|"
    r"sector_context_pending|public_price_reaudit"
)
_EVENT_DRIVEN_RE = re.compile(r"event_driven|earnings[-_]driven|aftershock")
_META_SPLIT_RE = re.compile(r"[;,|+]")
_TOKEN_SPLIT_RE = re.compile(r"[;|]")


class ContractValidationError(ValueError):
    """Raised when a manually frozen contract is not auditable."""


@dataclass(frozen=True)
class BacktestContract:
    """The minimum pre-outcome contract accepted by the replay engine."""

    sample_id: str
    symbol: str
    decision_date: pd.Timestamp
    direction: str
    primary_pattern: str
    internal_label: str
    order_branch: str
    entry_trigger: float | None
    structural_stop: float
    first_obstacle: float
    target_price: float
    max_hold_bars: int
    gap_policy: str
    label_source: str
    daily_context_window: str
    major_high_low_review: str
    ema20_50_200_review: str
    event_context: str
    contract_frozen: str
    lineage_id: str = ""
    market_context_id: str = ""
    daily_ema20_slope: str = ""
    daily_ema50_slope: str = ""
    h_l_ema_slope_gate: str = ""
    h_l_pullback_location: str = ""
    meta_confluence: str = ""
    meta_zone: str = ""
    meta_components: str = ""
    pre_entry_space_R: float | None = None
    space_status: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "BacktestContract":
        raw_internal_label = _as_string(row.get("internal_label")).upper()
        internal_label = {"NONE": "none", "PENDING": "pending"}.get(
            raw_internal_label, raw_internal_label
        )
        raw_primary_pattern = _as_string(row.get("primary_pattern")).upper()
        primary_pattern = "other" if raw_primary_pattern == "OTHER" else raw_primary_pattern
        return cls(
            sample_id=_as_string(row.get("sample_id")),
            symbol=_normalise_symbol(row.get("symbol")),
            decision_date=_parse_date(row.get("decision_date"), "decision_date"),
            direction=_as_string(row.get("direction")).lower(),
            primary_pattern=primary_pattern,
            internal_label=internal_label,
            order_branch=_as_string(row.get("order_branch")).lower(),
            entry_trigger=_parse_optional_float(row.get("entry_trigger"), "entry_trigger"),
            structural_stop=_parse_float(row.get("structural_stop"), "structural_stop"),
            first_obstacle=_parse_float(row.get("first_obstacle"), "first_obstacle"),
            target_price=_parse_float(row.get("target_price"), "target_price"),
            max_hold_bars=_parse_int(row.get("max_hold_bars"), "max_hold_bars"),
            gap_policy=_as_string(row.get("gap_policy")).lower(),
            label_source=_as_string(row.get("label_source")).lower(),
            daily_context_window=_as_string(row.get("daily_context_window")).lower(),
            major_high_low_review=_as_string(row.get("major_high_low_review")).lower(),
            ema20_50_200_review=_as_string(row.get("ema20_50_200_review")).lower(),
            event_context=_as_string(row.get("event_context")).lower(),
            contract_frozen=_as_string(row.get("contract_frozen")).lower(),
            lineage_id=_as_string(row.get("lineage_id")),
            market_context_id=_as_string(row.get("market_context_id")),
            daily_ema20_slope=_as_string(row.get("daily_ema20_slope")).lower(),
            daily_ema50_slope=_as_string(row.get("daily_ema50_slope")).lower(),
            h_l_ema_slope_gate=_as_string(row.get("h_l_ema_slope_gate")).lower(),
            h_l_pullback_location=_as_string(row.get("h_l_pullback_location")),
            meta_confluence=_as_string(row.get("meta_confluence")).lower(),
            meta_zone=_as_string(row.get("meta_zone")),
            meta_components=_as_string(row.get("meta_components")),
            pre_entry_space_R=_parse_optional_float(
                row.get("pre_entry_space_R"), "pre_entry_space_R"
            ),
            space_status=_normalise_space_status(row.get("space_status")),
        )

    def as_record(self) -> dict[str, Any]:
        record = asdict(self)
        record["decision_date"] = self.decision_date.strftime("%Y-%m-%d")
        return record


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        result = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return bool(result) if isinstance(result, (bool, np.bool_)) else False


def _as_string(value: Any) -> str:
    return "" if _is_missing(value) else str(value).strip()


def _normalise_symbol(value: Any) -> str:
    return _as_string(value).upper()


def _is_finite_numeric(value: Any) -> bool:
    if isinstance(value, (bool, np.bool_)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _parse_date(value: Any, field: str) -> pd.Timestamp:
    if _is_missing(value):
        raise ContractValidationError(f"{field} is required")
    try:
        timestamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise ContractValidationError(f"{field} is not a valid date: {value!r}") from exc
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_localize(None)
    return timestamp.normalize()


def _parse_float(value: Any, field: str) -> float:
    if _is_missing(value) or _as_string(value) == "":
        raise ContractValidationError(f"{field} is required")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ContractValidationError(f"{field} must be numeric: {value!r}") from exc
    if not math.isfinite(parsed):
        raise ContractValidationError(f"{field} must be finite: {value!r}")
    return parsed


def _parse_optional_float(value: Any, field: str) -> float | None:
    if _is_missing(value) or _as_string(value) == "":
        return None
    return _parse_float(value, field)


def _parse_int(value: Any, field: str) -> int:
    parsed = _parse_float(value, field)
    if parsed != int(parsed):
        raise ContractValidationError(f"{field} must be an integer: {value!r}")
    return int(parsed)


def _meta_component_names(value: str) -> list[str]:
    return [item.strip().lower() for item in _META_SPLIT_RE.split(value) if item.strip()]


def _normalise_date_index(index: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(index)
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_localize(None)
    return timestamp.normalize()


def _event_bucket(event_context: str) -> str:
    """Classify raw event evidence conservatively for summary stratification."""

    context = _as_string(event_context).lower()
    # Non-event clearance is an explicit token, not a substring. In particular,
    # `earnings_filter_passed=false` must never grant clearance.
    tokens = {token.strip() for token in _TOKEN_SPLIT_RE.split(context) if token.strip()}
    if any(
        any(marker in token for marker in _CLEARANCE_MARKERS)
        and _CLEARANCE_PATTERN.fullmatch(token) is None
        for token in tokens
    ):
        return "event_unverified_or_pending"
    if _UNVERIFIED_EVENT_RE.search(context):
        return "event_unverified_or_pending"
    if _EVENT_DRIVEN_RE.search(context):
        return "event_driven"
    if "earnings_adjacent" in context:
        return "earnings_adjacent"
    if (
        tokens.intersection({"ordinary_non_event", "ordinary_non_event=true"})
        and "gap_reprice" not in context
    ):
        return "ordinary_non_event"
    if any(
        _CLEARANCE_PATTERN.fullmatch(token) and not token.startswith("ordinary_non_event")
        for token in tokens
    ):
        return "event_reviewed_non_event"
    if context == "none":
        return "unknown"
    return "other_unclassified"


def _normalise_space_status(value: Any) -> str:
    raw = _as_string(value).lower()
    return _SPACE_STATUS_BY_LOWER.get(raw, raw)


def _contract_space_bucket(space_status: str, pre_entry_space_r: float | None) -> str:
    """Return only the pre-entry space evidence explicitly frozen in the contract."""

    status = _as_string(space_status).lower()
    if status in {"strict_ge_1r", "clearly_positive"}:
        return "strict_ge_1R"
    if status in {"borderline_ge_1r", "borderline"}:
        return "borderline"
    if status == "blocked":
        return "blocked"
    if status == "unknown":
        return "unknown_contract_space"
    if pre_entry_space_r is not None and not _is_missing(pre_entry_space_r):
        return "numeric_only"
    return "unknown_contract_space"


def _contract_eligibility(contract: BacktestContract) -> str:
    """Return the research replay status implied by the frozen H/L gate."""

    if contract.internal_label == "pending":
        return "pending"
    if contract.internal_label not in H_L_LABELS:
        return "eligible"
    if contract.h_l_ema_slope_gate in {"long_pass", "short_pass"}:
        return "eligible"
    if contract.h_l_ema_slope_gate == "fail_flat_or_opposite":
        return "observation_only"
    return "pending"


def _result_contract_eligibility(internal_label: Any, ema_gate: Any) -> str:
    """Derive result eligibility from the pre-entry H/L gate, never from outcome fields."""

    label = _as_string(internal_label).upper()
    gate = _as_string(ema_gate).lower()
    if label == "PENDING":
        return "pending"
    if label not in H_L_LABELS:
        return "eligible"
    expected_gate = "long_pass" if label in {"H1", "H2"} else "short_pass"
    if gate == expected_gate:
        return "eligible"
    if gate == "fail_flat_or_opposite":
        return "observation_only"
    return "pending"


def _validate_core_fields(contract: BacktestContract, errors: list[str]) -> set[str]:
    if not contract.sample_id:
        errors.append("sample_id is required")
    if not contract.symbol:
        errors.append("symbol is required")
    if contract.direction not in SUPPORTED_DIRECTIONS:
        errors.append(f"direction must be one of {sorted(SUPPORTED_DIRECTIONS)}")
    if contract.primary_pattern not in SUPPORTED_PATTERNS:
        errors.append(f"primary_pattern must be one of {sorted(SUPPORTED_PATTERNS)}")
    if contract.internal_label not in SUPPORTED_LABELS:
        errors.append(f"internal_label must be one of {sorted(SUPPORTED_LABELS)}")
    if contract.internal_label == "pending":
        errors.append("frozen replay contracts cannot use internal_label=pending")
    if contract.order_branch not in SUPPORTED_ORDER_BRANCHES:
        errors.append(f"order_branch must be one of {sorted(SUPPORTED_ORDER_BRANCHES)}")
    if contract.order_branch != "market_close" and contract.entry_trigger is None:
        errors.append("entry_trigger is required for stop_confirmation and limit_retest")
    if contract.order_branch == "market_close" and contract.gap_policy != "not_applicable":
        errors.append("market_close requires gap_policy=not_applicable")
    if (
        contract.order_branch != "market_close"
        and contract.gap_policy not in SUPPORTED_GAP_POLICIES - {"not_applicable"}
    ):
        errors.append(
            f"gap_policy must be one of {sorted(SUPPORTED_GAP_POLICIES - {'not_applicable'})}"
        )

    finite_numeric_fields: set[str] = set()
    for field_name, value in (
        ("structural_stop", contract.structural_stop),
        ("first_obstacle", contract.first_obstacle),
        ("target_price", contract.target_price),
    ):
        if _is_finite_numeric(value):
            finite_numeric_fields.add(field_name)
        else:
            errors.append(f"{field_name} must be finite")
    for field_name, value in (
        ("entry_trigger", contract.entry_trigger),
        ("pre_entry_space_R", contract.pre_entry_space_R),
    ):
        if value is not None:
            if _is_finite_numeric(value):
                finite_numeric_fields.add(field_name)
            else:
                errors.append(f"{field_name} must be finite")

    max_hold_bars_valid = isinstance(
        contract.max_hold_bars, (int, np.integer)
    ) and not isinstance(contract.max_hold_bars, (bool, np.bool_))
    if not max_hold_bars_valid:
        errors.append("max_hold_bars must be an integer")
    elif contract.max_hold_bars < 1:
        errors.append("max_hold_bars must be at least 1")

    if contract.label_source != "human_chart_review":
        errors.append("label_source must be human_chart_review")
    if contract.daily_context_window != ">=2y":
        errors.append("daily_context_window must be >=2y")
    if contract.major_high_low_review != "complete":
        errors.append("major_high_low_review must be complete")
    if contract.ema20_50_200_review != "complete":
        errors.append("ema20_50_200_review must be complete")
    if not contract.event_context:
        errors.append("event_context is required; use none when no event is known")
    if contract.contract_frozen != "yes":
        errors.append("contract_frozen must be yes")
    if not contract.lineage_id:
        errors.append("lineage_id is required for dependence control")
    return finite_numeric_fields


def _validate_space_and_pattern_fields(
    contract: BacktestContract,
    finite_numeric_fields: set[str],
    errors: list[str],
) -> None:
    space_status = _as_string(contract.space_status).lower()
    if space_status and space_status not in _SPACE_STATUS_BY_LOWER:
        errors.append(f"space_status must be one of {sorted(SUPPORTED_SPACE_STATUSES)}")
    if space_status in {"strict_ge_1r", "clearly_positive"}:
        if contract.pre_entry_space_R is None:
            errors.append("strict space_status requires pre_entry_space_R")
        elif "pre_entry_space_R" in finite_numeric_fields and contract.pre_entry_space_R < 1:
            errors.append("strict space_status requires pre_entry_space_R >= 1")
    if space_status == "blocked":
        if contract.pre_entry_space_R is None:
            errors.append("blocked space_status requires pre_entry_space_R")
        elif "pre_entry_space_R" in finite_numeric_fields and contract.pre_entry_space_R > 0:
            errors.append("blocked space_status requires pre_entry_space_R <= 0")

    if contract.internal_label == "H3_L3":
        errors.append("internal_label H3_L3 is ambiguous; use H3 or L3")
    if contract.internal_label == "H3" and contract.direction != "long":
        errors.append("H3 contracts must have direction=long")
    if contract.internal_label == "L3" and contract.direction != "short":
        errors.append("L3 contracts must have direction=short")
    if contract.internal_label in THIRD_PUSH_LABELS:
        if contract.primary_pattern != "H3_L3":
            errors.append("H3/L3 contracts must have primary_pattern=H3_L3")
        if contract.h_l_ema_slope_gate != "not_applicable":
            errors.append("H3/L3 contracts require h_l_ema_slope_gate=not_applicable")
    if contract.primary_pattern == "H3_L3" and contract.internal_label not in THIRD_PUSH_LABELS:
        errors.append("primary_pattern H3_L3 requires internal_label H3 or L3")
    if contract.primary_pattern == "H1_L1" and contract.internal_label not in {"H1", "L1"}:
        errors.append("primary_pattern H1_L1 requires internal_label H1 or L1")
    if contract.primary_pattern == "H2_L2" and contract.internal_label not in {"H2", "L2"}:
        errors.append("primary_pattern H2_L2 requires internal_label H2 or L2")
    if contract.primary_pattern == "BOP" and contract.internal_label in H_L_LABELS | THIRD_PUSH_LABELS:
        errors.append(
            "BOP contracts cannot use H/L or H3/L3 as internal_label; keep them in secondary_context"
        )


def _validate_hl_ema_and_meta_fields(contract: BacktestContract, errors: list[str]) -> None:
    for field_name, slope in (
        ("daily_ema20_slope", contract.daily_ema20_slope),
        ("daily_ema50_slope", contract.daily_ema50_slope),
    ):
        if slope and slope not in SUPPORTED_EMA_SLOPES:
            errors.append(f"{field_name} must be one of {sorted(SUPPORTED_EMA_SLOPES)}")
    if contract.h_l_ema_slope_gate and contract.h_l_ema_slope_gate not in SUPPORTED_H_L_EMA_GATES:
        errors.append(f"h_l_ema_slope_gate must be one of {sorted(SUPPORTED_H_L_EMA_GATES)}")
    if contract.meta_confluence and contract.meta_confluence not in SUPPORTED_META_CONFLUENCE:
        errors.append(f"meta_confluence must be one of {sorted(SUPPORTED_META_CONFLUENCE)}")
    if contract.meta_confluence == "present":
        if not contract.meta_zone:
            errors.append("meta_zone is required when meta_confluence=present")
        if len(set(_meta_component_names(contract.meta_components))) < 2:
            errors.append(
                "meta_components must name at least two independent sources "
                "when meta_confluence=present"
            )

    if contract.internal_label in H_L_LABELS:
        if contract.internal_label in {"H1", "H2"} and contract.direction != "long":
            errors.append("H1/H2 contracts must have direction=long")
        if contract.internal_label in {"L1", "L2"} and contract.direction != "short":
            errors.append("L1/L2 contracts must have direction=short")
        for field_name, value in (
            ("daily_ema20_slope", contract.daily_ema20_slope),
            ("daily_ema50_slope", contract.daily_ema50_slope),
            ("h_l_ema_slope_gate", contract.h_l_ema_slope_gate),
            ("h_l_pullback_location", contract.h_l_pullback_location),
            ("meta_confluence", contract.meta_confluence),
        ):
            if not value:
                errors.append(f"{field_name} is required for H1/H2/L1/L2")
        if contract.h_l_ema_slope_gate == "not_applicable":
            errors.append("H1/H2/L1/L2 cannot use h_l_ema_slope_gate=not_applicable")

        long_label = contract.internal_label in {"H1", "H2"}
        expected_pass = "long_pass" if long_label else "short_pass"
        expected_slope = "up" if long_label else "down"
        if contract.h_l_ema_slope_gate in {"long_pass", "short_pass"}:
            if contract.h_l_ema_slope_gate != expected_pass:
                errors.append(f"{contract.internal_label} requires {expected_pass}")
        if contract.h_l_ema_slope_gate == expected_pass:
            if (
                contract.daily_ema20_slope != expected_slope
                or contract.daily_ema50_slope != expected_slope
            ):
                errors.append(
                    f"{expected_pass} requires both Daily EMA20 and EMA50 slope={expected_slope}"
                )
        elif contract.h_l_ema_slope_gate == "fail_flat_or_opposite":
            if "unknown" in {contract.daily_ema20_slope, contract.daily_ema50_slope}:
                errors.append(
                    "unknown EMA slope must use h_l_ema_slope_gate=pending, "
                    "not fail_flat_or_opposite"
                )
            if (
                contract.daily_ema20_slope == expected_slope
                and contract.daily_ema50_slope == expected_slope
            ):
                errors.append(
                    "fail_flat_or_opposite requires at least one EMA20/EMA50 slope "
                    "to be flat or opposite"
                )
        elif contract.h_l_ema_slope_gate not in {"pending", "long_pass", "short_pass"}:
            errors.append(
                f"{contract.internal_label} requires {expected_pass}, "
                "fail_flat_or_opposite, or pending"
            )
    elif contract.h_l_ema_slope_gate not in {"", "not_applicable"}:
        errors.append(
            "h_l_ema_slope_gate is only applicable to internal_label H1/H2/L1/L2 "
            "or must be not_applicable"
        )


def _validate_entry_geometry(
    contract: BacktestContract,
    entry_reference: float | None,
    finite_numeric_fields: set[str],
    errors: list[str],
) -> None:
    if entry_reference is None:
        return
    if not _is_finite_numeric(entry_reference):
        errors.append("entry reference must be finite")
        return
    if contract.direction == "long":
        if "structural_stop" in finite_numeric_fields and contract.structural_stop >= entry_reference:
            errors.append("long structural_stop must be below the entry reference")
        if "first_obstacle" in finite_numeric_fields and contract.first_obstacle <= entry_reference:
            errors.append("long first_obstacle must be above the entry reference")
        if "target_price" in finite_numeric_fields and contract.target_price <= entry_reference:
            errors.append("long target_price must be above the entry reference")
    elif contract.direction == "short":
        if "structural_stop" in finite_numeric_fields and contract.structural_stop <= entry_reference:
            errors.append("short structural_stop must be above the entry reference")
        if "first_obstacle" in finite_numeric_fields and contract.first_obstacle >= entry_reference:
            errors.append("short first_obstacle must be below the entry reference")
        if "target_price" in finite_numeric_fields and contract.target_price >= entry_reference:
            errors.append("short target_price must be below the entry reference")


def validate_contract(contract: BacktestContract, entry_reference: float | None = None) -> None:
    """Validate that a manually frozen contract is complete and geometrically consistent."""

    errors: list[str] = []
    finite_numeric_fields = _validate_core_fields(contract, errors)
    _validate_space_and_pattern_fields(contract, finite_numeric_fields, errors)
    _validate_hl_ema_and_meta_fields(contract, errors)
    _validate_entry_geometry(contract, entry_reference, finite_numeric_fields, errors)
    if errors:
        raise ContractValidationError(
            f"{contract.sample_id or '<unknown>'}: " + "; ".join(errors)
        )


def _normalise_price_columns(frame: pd.DataFrame) -> pd.DataFrame:
    rename: dict[str, str] = {}
    for column in frame.columns:
        key = str(column).strip().lower().replace(" ", "_")
        canonical = PRICE_COLUMN_ALIASES.get(key)
        if canonical:
            rename[column] = canonical
    frame = frame.rename(columns=rename)
    duplicates = [column for column in PRICE_COLUMNS if list(frame.columns).count(column) > 1]
    if duplicates:
        raise ValueError(f"duplicate price columns after normalization: {sorted(set(duplicates))}")
    return frame


def load_prices(path: str | Path, default_symbol: str | None = None) -> pd.DataFrame:
    """Load a combined or single-symbol OHLCV CSV for the replay engine."""

    try:
        frame = _normalise_price_columns(pd.read_csv(path))
    except pd.errors.EmptyDataError as exc:
        raise ValueError("price CSV contains no rows or columns") from exc
    missing = sorted({"Date", "Open", "High", "Low", "Close"} - set(frame.columns))
    if missing:
        raise ValueError(f"price CSV is missing required columns: {missing}")
    if "Symbol" not in frame.columns:
        if not default_symbol:
            raise ValueError(
                "price CSV has no Symbol column; pass --symbol for a single-symbol file"
            )
        frame["Symbol"] = _normalise_symbol(default_symbol)
    else:
        frame["Symbol"] = frame["Symbol"].map(_normalise_symbol)
    if frame["Symbol"].eq("").any():
        raise ValueError("price CSV contains an empty Symbol")

    try:
        frame["Date"] = pd.to_datetime(frame["Date"], errors="coerce")
        if frame["Date"].dt.tz is not None:
            frame["Date"] = frame["Date"].dt.tz_localize(None)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("price CSV contains invalid or mixed-timezone Date values") from exc
    if frame["Date"].isna().any():
        raise ValueError("price CSV contains an invalid Date")
    for column in ("Open", "High", "Low", "Close"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "Volume" not in frame.columns:
        frame["Volume"] = 0.0
    else:
        # Only an absent optional column gets the neutral default. A present
        # malformed/missing observation must fail the finite-data check below.
        frame["Volume"] = pd.to_numeric(frame["Volume"], errors="coerce")

    if frame[["Open", "High", "Low", "Close"]].isna().any().any():
        raise ValueError("price CSV contains a missing or non-numeric OHLC value")
    if not np.isfinite(
        frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(dtype=float)
    ).all():
        raise ValueError("price CSV contains a non-finite OHLCV value")
    invalid_ohlc = (
        (frame[["Open", "High", "Low", "Close"]] <= 0).any(axis=1)
        | (frame["High"] < frame[["Open", "Close", "Low"]].max(axis=1))
        | (frame["Low"] > frame[["Open", "Close", "High"]].min(axis=1))
        | (frame["High"] < frame["Low"])
        | (frame["Volume"] < 0)
    )
    if invalid_ohlc.any():
        bad_rows = frame.index[invalid_ohlc].tolist()[:5]
        raise ValueError(f"price CSV contains invalid OHLCV rows at source rows {bad_rows}")

    frame["Date"] = frame["Date"].dt.normalize()
    if frame.duplicated(subset=["Symbol", "Date"], keep=False).any():
        raise ValueError("price CSV contains duplicate Symbol/Date rows")
    return frame.sort_values(["Symbol", "Date"]).set_index("Date")


def load_contracts(path: str | Path) -> list[BacktestContract]:
    """Load and validate the pre-outcome contract CSV."""

    try:
        frame = pd.read_csv(path)
    except pd.errors.EmptyDataError as exc:
        raise ContractValidationError("contract CSV contains no rows or columns") from exc
    frame.columns = [str(column).strip() for column in frame.columns]
    missing = sorted(REQUIRED_CONTRACT_COLUMNS - set(frame.columns))
    if missing:
        raise ContractValidationError(f"contract CSV is missing required columns: {missing}")

    contracts: list[BacktestContract] = []
    seen_ids: set[str] = set()
    seen_contract_families: set[tuple[str, str, str, str, str, str]] = set()
    for row_number, row in enumerate(frame.to_dict(orient="records"), start=2):
        try:
            contract = BacktestContract.from_row(row)
            validate_contract(contract)
        except ContractValidationError as exc:
            raise ContractValidationError(f"contract CSV row {row_number}: {exc}") from exc
        sample_identity = contract.sample_id.casefold()
        if sample_identity in seen_ids:
            raise ContractValidationError(f"duplicate sample_id: {contract.sample_id}")
        contract_family = (
            contract.symbol,
            contract.decision_date.strftime("%Y-%m-%d"),
            contract.direction,
            contract.primary_pattern,
            contract.internal_label,
            contract.lineage_id.casefold(),
        )
        if contract_family in seen_contract_families:
            raise ContractValidationError(
                "duplicate contract family (same symbol/date/direction/pattern/label/lineage); "
                "choose one order branch before replay: "
                f"{contract.symbol}/{contract.decision_date.strftime('%Y-%m-%d')}/"
                f"{contract.primary_pattern}/{contract.internal_label}/{contract.lineage_id}"
            )
        seen_ids.add(sample_identity)
        seen_contract_families.add(contract_family)
        contracts.append(contract)
    if not contracts:
        raise ContractValidationError("contract CSV contains no rows")
    return contracts
