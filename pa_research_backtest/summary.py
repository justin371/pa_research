"""Descriptive summary statistics, provenance audits, and independence guards."""

from __future__ import annotations

from typing import Any

import backtesting
import numpy as np
import pandas as pd

from .contracts import (
    BacktestContract,
    COMPLETED_PATH_RESULTS,
    ContractValidationError,
    ENGINE_VERSION,
    H_L_LABELS,
    SUPPORTED_EMA_SLOPES,
    SUPPORTED_H_L_EMA_GATES,
    SUPPORTED_META_CONFLUENCE,
    SUPPORTED_SPACE_STATUSES,
    TRADE_RESULTS,
    _contract_space_bucket,
    _event_bucket,
    _is_finite_numeric,
    _result_contract_eligibility,
    validate_contract,
)

_R_TOLERANCE = 1e-12
_VALID_SPACE_STATUSES_LOWER = {item.lower() for item in SUPPORTED_SPACE_STATUSES}
_REQUIRED_PRE_ENTRY_FIELDS = (
    "sample_id",
    "symbol",
    "decision_date",
    "direction",
    "primary_pattern",
    "internal_label",
    "order_branch",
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
)
_PRE_ENTRY_RESULT_COLUMNS = (
    "sample_id",
    "symbol",
    "decision_date",
    "direction",
    "primary_pattern",
    "internal_label",
    "order_branch",
    "planned_entry_trigger",
    "lineage_id",
    "market_context_id",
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
    "daily_ema20_slope",
    "daily_ema50_slope",
    "h_l_ema_slope_gate",
    "h_l_pullback_location",
    "meta_confluence",
    "meta_zone",
    "meta_components",
    "pre_entry_space_R",
    "space_status",
    "entry_date",
    "exit_date",
)
_STRATIFICATION_COLUMNS = [
    "lineage_id",
    "daily_ema20_slope",
    "daily_ema50_slope",
    "h_l_ema_slope_gate",
    "meta_confluence",
    "contract_eligibility",
    "pre_entry_provenance_status",
]
_SUMMARY_LIMITATIONS = [
    "manual_chart_review labels only; no pattern recognition or symbol discovery",
    "results are descriptive and do not establish a validated win rate",
    "the win-rate denominator requires win_rate_eligible=yes, filled, comparable evidence, no ambiguity or incomplete horizon, a win/loss/scratch result, and finite realized_R",
    "same-bar stop/target ambiguity is excluded from the win-rate denominator",
    "each contract must be frozen before its outcome and must carry >=2y Daily context evidence",
    "lineage_id is preserved for dependence control; contracts sharing a lineage are not independent samples",
    "same sample_id or contract-family duplicates are excluded from the completed denominator; all copies remain visible in duplicate counters",
    "market_context_id is optional manual dependence evidence; missing or shared market context withholds the independence-adjusted rate",
    "overlapping same-symbol held intervals are a dependence diagnostic and withhold the independence-adjusted rate",
    "win_rate_pct is row-based descriptive output; an independence-adjusted rate is withheld when identity, lineage, market context or exposure independence is unresolved",
    "event_bucket is conservative; event-unverified, pending, unknown and unclassified contexts are never upgraded to ordinary_non_event",
    "ordinary_non_event_strict_space statistics use only explicit pre-entry space evidence; blank legacy space fields remain unknown",
    "H1/H2/L1/L2 require the matching Daily EMA20/EMA50 slope gate; failed gates remain observation_only and are excluded",
    "event_bucket and contract_space_bucket are recomputed from raw pre-entry fields; supplied derived values are diagnostic only",
    "when H/L EMA gate provenance is present, contract eligibility is recomputed from that gate and mismatches are excluded from the completed denominator",
    "completed trades also require complete pre-entry provenance; missing contract/event/planned-trigger/H-L evidence is descriptive only and is bucketed as pre_entry_provenance_incomplete",
    "META is recorded and stratified as a confluence field; it is not an entry trigger or authorization",
]


def _as_text_series(series: pd.Series, fill_value: str = "") -> pd.Series:
    return series.astype(object).fillna(fill_value).astype(str).str.strip()


def _result_text_series(frame: pd.DataFrame, column: str) -> pd.Series:
    if column not in frame:
        return pd.Series("", index=frame.index, dtype="object")
    return _as_text_series(frame[column])


def _canonical_text_series(frame: pd.DataFrame, column: str) -> pd.Series:
    if column not in frame:
        return pd.Series("", index=frame.index, dtype="object")
    return _as_text_series(frame[column]).str.casefold()


def _canonical_date_series(frame: pd.DataFrame, column: str) -> pd.Series:
    raw = _canonical_text_series(frame, column)
    parsed = pd.to_datetime(raw.replace("", np.nan), errors="coerce")
    normalised = raw.copy()
    valid = parsed.notna()
    normalised.loc[valid] = parsed.loc[valid].dt.strftime("%Y-%m-%d")
    return normalised


def _identity_key(frame: pd.DataFrame, columns: list[str]) -> pd.Series:
    parts = [
        _canonical_date_series(frame, column)
        if column == "decision_date"
        else _canonical_text_series(frame, column)
        for column in columns
    ]
    key = parts[0].copy()
    complete = parts[0].ne("")
    for part in parts[1:]:
        key = key + "|" + part
        complete &= part.ne("")
    return key.where(complete, "")


def _duplicate_identity_mask(values: pd.Series) -> tuple[pd.Series, int, int, int]:
    nonempty = values[values != ""]
    counts = nonempty.value_counts()
    duplicate_counts = counts[counts > 1]
    mask = values.ne("") & values.isin(duplicate_counts.index)
    row_count = int(duplicate_counts.sum()) if not duplicate_counts.empty else 0
    group_count = int(len(duplicate_counts))
    extra_count = int((duplicate_counts - 1).sum()) if not duplicate_counts.empty else 0
    return mask, group_count, row_count, extra_count


def _safe_mean(values: pd.Series) -> float | None:
    numeric = pd.to_numeric(values, errors="coerce").dropna()
    return float(numeric.mean()) if not numeric.empty else None


def _safe_median(values: pd.Series) -> float | None:
    numeric = pd.to_numeric(values, errors="coerce").dropna()
    return float(numeric.median()) if not numeric.empty else None


def _pre_entry_provenance(frame: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Classify whether each result row retains valid pre-entry frozen evidence."""

    row_count = len(frame)
    missing_by_row: list[list[str]] = [[] for _ in range(row_count)]

    def mark(field: str, condition: pd.Series) -> None:
        if not condition.any():
            return
        for position in np.flatnonzero(condition.to_numpy(dtype=bool, copy=False)):
            bucket = missing_by_row[int(position)]
            if field not in bucket:
                bucket.append(field)

    text_cache: dict[str, pd.Series] = {}

    def text_col(name: str) -> pd.Series:
        series = text_cache.get(name)
        if series is None:
            series = _result_text_series(frame, name)
            text_cache[name] = series
        return series

    for field in _REQUIRED_PRE_ENTRY_FIELDS:
        mark(field, text_col(field).eq(""))
    mark("contract_frozen", text_col("contract_frozen").str.lower().ne("yes"))
    order_branches = text_col("order_branch").str.lower()
    mark(
        "planned_entry_trigger",
        order_branches.ne("market_close") & text_col("planned_entry_trigger").eq(""),
    )

    labels = text_col("internal_label").str.upper()
    directions = text_col("direction").str.lower()
    h_l_rows = labels.isin(H_L_LABELS)
    mark("direction", h_l_rows & labels.isin({"H1", "H2"}) & directions.ne("long"))
    mark("direction", h_l_rows & labels.isin({"L1", "L2"}) & directions.ne("short"))

    for field in (
        "daily_ema20_slope",
        "daily_ema50_slope",
        "h_l_ema_slope_gate",
        "h_l_pullback_location",
        "meta_confluence",
    ):
        mark(field, h_l_rows & text_col(field).eq(""))
    for field in ("daily_ema20_slope", "daily_ema50_slope"):
        mark(field, h_l_rows & ~text_col(field).str.lower().isin(SUPPORTED_EMA_SLOPES))
    ema_gate = text_col("h_l_ema_slope_gate").str.lower()
    mark(
        "h_l_ema_slope_gate",
        h_l_rows & ~ema_gate.isin(SUPPORTED_H_L_EMA_GATES - {"not_applicable"}),
    )
    meta_confluence = text_col("meta_confluence").str.lower()
    mark("meta_confluence", h_l_rows & ~meta_confluence.isin(SUPPORTED_META_CONFLUENCE))
    mark(
        "meta_zone",
        h_l_rows & meta_confluence.eq("present") & text_col("meta_zone").eq(""),
    )
    mark(
        "meta_components",
        h_l_rows & meta_confluence.eq("present") & text_col("meta_components").eq(""),
    )

    space_status = text_col("space_status").str.lower()
    mark("space_status", space_status.ne("") & ~space_status.isin(_VALID_SPACE_STATUSES_LOWER))
    space_value = pd.to_numeric(text_col("pre_entry_space_R"), errors="coerce")
    strict_space = space_status.isin({"strict_ge_1r", "clearly_positive"})
    mark("pre_entry_space_R", strict_space & space_value.isna())
    mark("pre_entry_space_R", strict_space & space_value.notna() & space_value.lt(1))
    mark("pre_entry_space_R", space_status.eq("blocked") & space_value.isna())
    mark("pre_entry_space_R", space_status.eq("blocked") & space_value.gt(0))

    # Reuse the canonical frozen-contract schema and entry geometry checks so
    # imported rows cannot bypass validation with merely non-empty text.
    records = frame.to_dict(orient="records")
    for position, record in enumerate(records):
        if missing_by_row[position]:
            continue
        contract_record = dict(record, entry_trigger=record.get("planned_entry_trigger"))
        try:
            contract = BacktestContract.from_row(contract_record)
            validate_contract(
                contract,
                entry_reference=(
                    contract.entry_trigger if contract.order_branch != "market_close" else None
                ),
            )
            if record.get("fill_status") == "filled":
                actual_entry = record.get("entry_price")
                if isinstance(actual_entry, (bool, np.bool_)):
                    raise ValueError("entry price must be numeric, not boolean")
                validate_contract(contract, entry_reference=float(actual_entry))
        except (ContractValidationError, TypeError, ValueError, OverflowError):
            missing_by_row[position].append("invalid_frozen_contract")

    missing_fields = pd.Series(
        [";".join(fields) for fields in missing_by_row],
        index=frame.index,
        dtype="object",
    )
    status = missing_fields.map(lambda value: "incomplete" if value else "complete")
    return status, missing_fields


def _exposure_overlap_stats(frame: pd.DataFrame) -> tuple[pd.Series, int, int]:
    """Find overlapping held intervals for non-duplicate filled result rows."""

    overlap = pd.Series(False, index=frame.index, dtype="bool")
    candidate = frame.loc[
        frame["fill_status"].eq("filled")
        & ~frame["_duplicate_result_row"]
        & frame["_symbol_key"].ne("")
    ].copy()
    if candidate.empty:
        return overlap, 0, 0
    candidate["_entry_ts"] = pd.to_datetime(candidate["entry_date"], errors="coerce")
    candidate["_exit_ts"] = pd.to_datetime(candidate["exit_date"], errors="coerce")
    candidate = candidate.loc[
        candidate["_entry_ts"].notna()
        & candidate["_exit_ts"].notna()
        & (candidate["_exit_ts"] >= candidate["_entry_ts"])
    ]
    if candidate.empty:
        return overlap, 0, 0

    group_count = 0
    for _, symbol_group in candidate.groupby("_symbol_key", sort=False):
        ordered = symbol_group.sort_values(["_entry_ts", "_exit_ts"])
        component_indices: list[Any] = []
        component_end: pd.Timestamp | None = None

        def flush_component() -> None:
            nonlocal group_count
            if len(component_indices) > 1:
                overlap.loc[component_indices] = True
                group_count += 1

        for index, row in ordered.iterrows():
            entry = row["_entry_ts"]
            exit_ = row["_exit_ts"]
            if component_end is None or entry > component_end:
                flush_component()
                component_indices = [index]
                component_end = exit_
            else:
                component_indices.append(index)
                if exit_ > component_end:
                    component_end = exit_
        flush_component()
    return overlap, group_count, int(overlap.sum())


def _prepare_result_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize result fields before any denominator or group calculation."""

    has_ema_gate_provenance = "h_l_ema_slope_gate" in frame.columns
    for column in _PRE_ENTRY_RESULT_COLUMNS:
        if column not in frame:
            frame[column] = ""

    frame["lineage_id"] = _as_text_series(frame["lineage_id"])
    frame["market_context_id"] = _as_text_series(frame["market_context_id"])
    frame["_sample_id_key"] = _canonical_text_series(frame, "sample_id")
    frame["_symbol_key"] = _canonical_text_series(frame, "symbol")
    frame["_lineage_key"] = _canonical_text_series(frame, "lineage_id")
    frame["_market_context_key"] = _canonical_text_series(frame, "market_context_id")
    frame["_contract_family_key"] = _identity_key(
        frame,
        [
            "symbol",
            "decision_date",
            "direction",
            "primary_pattern",
            "internal_label",
            "lineage_id",
        ],
    )
    sample_duplicate, sample_group_count, sample_row_count, sample_extra_count = (
        _duplicate_identity_mask(frame["_sample_id_key"])
    )
    family_duplicate, family_group_count, family_row_count, family_extra_count = (
        _duplicate_identity_mask(frame["_contract_family_key"])
    )
    frame["_duplicate_result_row"] = sample_duplicate | family_duplicate
    frame["_missing_result_identity"] = (
        frame["_sample_id_key"].eq("") & frame["_contract_family_key"].eq("")
    )
    frame.attrs["sample_id_group_count"] = sample_group_count
    frame.attrs["sample_id_row_count"] = sample_row_count
    frame.attrs["sample_id_extra_count"] = sample_extra_count
    frame.attrs["contract_family_group_count"] = family_group_count
    frame.attrs["contract_family_row_count"] = family_row_count
    frame.attrs["contract_family_extra_count"] = family_extra_count

    for column, default in (
        ("trade_result", ""),
        ("win_rate_eligible", "no"),
        ("evidence_status", "unknown"),
        ("fill_status", "unknown"),
        ("ambiguous_intrabar", "unknown"),
        ("path_result", ""),
    ):
        if column not in frame:
            frame[column] = default
        fill_value = "unknown" if column == "ambiguous_intrabar" else ""
        frame[column] = _as_text_series(frame[column], fill_value).str.lower()

    if "realized_R" not in frame:
        frame["realized_R"] = None

    pre_entry_status, pre_entry_missing_fields = _pre_entry_provenance(frame)
    frame["pre_entry_provenance_status"] = pre_entry_status
    frame["pre_entry_provenance_missing_fields"] = pre_entry_missing_fields
    frame.attrs["pre_entry_provenance_incomplete_count"] = int(
        pre_entry_status.eq("incomplete").sum()
    )

    if "contract_eligibility" not in frame:
        frame["contract_eligibility"] = ""
    declared_contract_eligibility = _as_text_series(frame["contract_eligibility"]).str.lower()
    if has_ema_gate_provenance:
        derived_contract_eligibility = pd.Series(
            [
                _result_contract_eligibility(label, gate)
                for label, gate in zip(frame["internal_label"], frame["h_l_ema_slope_gate"])
            ],
            index=frame.index,
            dtype="object",
        )
        mismatch = declared_contract_eligibility.ne("") & declared_contract_eligibility.ne(
            derived_contract_eligibility
        )
        frame["contract_eligibility"] = derived_contract_eligibility
        frame["_contract_eligibility_guard"] = True
        frame["_contract_eligibility_mismatch"] = mismatch
        frame.attrs["contract_eligibility_mismatch_count"] = int(mismatch.sum())
    else:
        frame["_contract_eligibility_guard"] = False
        frame["_contract_eligibility_mismatch"] = False
        frame.attrs["contract_eligibility_mismatch_count"] = 0

    overlap, overlap_group_count, overlap_row_count = _exposure_overlap_stats(frame)
    frame["_exposure_overlap_row"] = overlap
    frame.attrs["exposure_overlap_group_count"] = overlap_group_count
    frame.attrs["exposure_overlap_row_count"] = overlap_row_count
    return frame


def _result_economics_valid(frame: pd.DataFrame) -> pd.Series:
    """Verify one-unit filled-result accounting independently of claimed R."""

    valid = pd.Series(True, index=frame.index, dtype="bool")
    values: dict[str, pd.Series] = {}
    for field in (
        "entry_price",
        "exit_price",
        "structural_stop",
        "risk_per_unit",
        "gross_pnl",
        "net_pnl",
        "commission_paid",
        "realized_R",
    ):
        raw = frame.get(field, pd.Series(None, index=frame.index, dtype="object"))
        valid &= raw.map(_is_finite_numeric)
        values[field] = pd.to_numeric(raw, errors="coerce")

    entry, exit_price = values["entry_price"], values["exit_price"]
    risk, net = values["risk_per_unit"], values["net_pnl"]
    expected_risk = (entry - values["structural_stop"]).abs()
    sign = np.where(_result_text_series(frame, "direction").str.lower().eq("long"), 1, -1)
    expected_gross = (exit_price - entry) * sign
    valid &= entry.gt(0) & exit_price.gt(0) & risk.gt(0) & values["commission_paid"].ge(0)
    for actual, expected in (
        (risk, expected_risk),
        (values["gross_pnl"], expected_gross),
        (net, expected_gross - values["commission_paid"]),
        (values["realized_R"], net / risk.where(risk.gt(0))),
    ):
        valid &= np.isclose(actual, expected, rtol=1e-9, atol=1e-12, equal_nan=False)
    return valid


def _completed_trade_mask(frame: pd.DataFrame) -> pd.Series:
    """Return the strict, auditable win-rate denominator mask."""

    realized_r = pd.to_numeric(frame["realized_R"], errors="coerce")
    result_sign_consistent = (
        (frame["trade_result"].eq("win") & realized_r.gt(_R_TOLERANCE))
        | (frame["trade_result"].eq("loss") & realized_r.lt(-_R_TOLERANCE))
        | (frame["trade_result"].eq("scratch") & realized_r.abs().le(_R_TOLERANCE))
    )
    false_series = pd.Series(False, index=frame.index, dtype="bool")
    duplicate_rows = frame.get("_duplicate_result_row", false_series)
    contract_eligibility_guard = frame.get("_contract_eligibility_guard", false_series)
    contract_eligibility = frame.get(
        "contract_eligibility", pd.Series("", index=frame.index, dtype="object")
    )
    eligibility_mismatch = frame.get("_contract_eligibility_mismatch", false_series)
    pre_entry_provenance_status = frame.get(
        "pre_entry_provenance_status",
        pd.Series("incomplete", index=frame.index, dtype="object"),
    )
    return (
        frame["trade_result"].isin(TRADE_RESULTS)
        & frame["win_rate_eligible"].eq("yes")
        & frame["evidence_status"].eq("comparable")
        & frame["fill_status"].eq("filled")
        & frame["ambiguous_intrabar"].eq("no")
        & frame["path_result"].isin(COMPLETED_PATH_RESULTS)
        & ~duplicate_rows
        & (~contract_eligibility_guard | contract_eligibility.eq("eligible"))
        & ~eligibility_mismatch
        & pre_entry_provenance_status.eq("complete")
        & realized_r.notna()
        & np.isfinite(realized_r)
        & result_sign_consistent
        & _result_economics_valid(frame)
    )


def _outcome_bucket_series(frame: pd.DataFrame, completed: pd.Series) -> pd.Series:
    """Assign each row one mutually exclusive outcome or exclusion bucket."""

    buckets = pd.Series("other_excluded", index=frame.index, dtype="object")
    buckets.loc[completed] = "completed_win_loss_scratch"
    not_completed = ~completed
    rules = (
        (
            "eligibility_flag_mismatch",
            not_completed
            & (frame["trade_result"].isin(TRADE_RESULTS) != frame["win_rate_eligible"].eq("yes")),
        ),
        ("eligibility_guard_excluded", not_completed & frame["win_rate_eligible"].eq("yes")),
        (
            "ambiguous_intrabar",
            not_completed
            & (frame["ambiguous_intrabar"].eq("yes") | frame["path_result"].eq("ambiguous")),
        ),
        ("incomplete_horizon", not_completed & frame["path_result"].eq("incomplete-horizon")),
        ("missing_path_result", not_completed & frame["path_result"].eq("")),
        ("opening_skip", not_completed & frame["fill_status"].eq("opening-skip")),
        ("no_fill", not_completed & frame["fill_status"].eq("no-fill")),
        ("unproven", not_completed & frame["fill_status"].eq("unproven")),
        (
            "configuration_error",
            not_completed & frame["path_result"].eq("configuration-error-insufficient-cash"),
        ),
        (
            "observation_only",
            not_completed
            & (
                frame["fill_status"].eq("not-traded")
                | frame["evidence_status"].eq("observation_only")
            ),
        ),
        (
            "pre_entry_provenance_incomplete",
            not_completed & frame["pre_entry_provenance_status"].eq("incomplete"),
        ),
        (
            "duplicate_result",
            frame.get("_duplicate_result_row", pd.Series(False, index=frame.index, dtype="bool")),
        ),
    )
    for label, mask in rules:
        buckets.loc[mask] = label
    return buckets


def _aggregate_group(
    group: pd.DataFrame,
    group_completed_mask: pd.Series | None = None,
) -> dict[str, Any]:
    mask = _completed_trade_mask(group) if group_completed_mask is None else group_completed_mask
    completed = group[mask]
    r_values = pd.to_numeric(completed["realized_R"], errors="coerce").dropna()
    wins = int((completed["trade_result"] == "win").sum())
    losses = int((completed["trade_result"] == "loss").sum())
    scratches = int((completed["trade_result"] == "scratch").sum())
    gross_wins = float(r_values[r_values > 0].sum()) if not r_values.empty else 0.0
    gross_losses = float(r_values[r_values < 0].sum()) if not r_values.empty else 0.0
    profit_factor = gross_wins / abs(gross_losses) if gross_losses < 0 else None
    event_context_values = sorted(
        {str(value) for value in group["event_context"].dropna().tolist() if str(value).strip()}
    )
    first_row = group.iloc[0]
    return {
        "primary_pattern": first_row["primary_pattern"],
        "internal_label": first_row["internal_label"],
        "direction": first_row["direction"],
        "pre_entry_provenance_status": first_row["pre_entry_provenance_status"],
        "lineage_id": first_row["lineage_id"],
        "market_context_id": first_row["market_context_id"],
        "daily_ema20_slope": first_row["daily_ema20_slope"],
        "daily_ema50_slope": first_row["daily_ema50_slope"],
        "h_l_ema_slope_gate": first_row["h_l_ema_slope_gate"],
        "meta_confluence": first_row["meta_confluence"],
        "event_bucket": first_row["event_bucket"],
        "contract_space_bucket": first_row["contract_space_bucket"],
        "contract_eligibility": first_row["contract_eligibility"],
        "order_branch": first_row["order_branch"],
        "event_context": event_context_values[0] if len(event_context_values) == 1 else "multiple",
        "event_context_values": event_context_values,
        "sample_count": int(len(group)),
        "filled_count": int((group["fill_status"] == "filled").sum()),
        "duplicate_result_count": int(group["_duplicate_result_row"].sum()),
        "win_rate_eligible_count": int((group["win_rate_eligible"] == "yes").sum()),
        "win_rate_eligibility_mismatch_count": int(
            (group["trade_result"].isin(TRADE_RESULTS) != group["win_rate_eligible"].eq("yes")).sum()
        ),
        "win_rate_guard_exclusion_count": int(
            ((group["win_rate_eligible"] == "yes") & ~mask).sum()
        ),
        "completed_trade_count": int(len(completed)),
        "wins": wins,
        "losses": losses,
        "scratches": scratches,
        "ambiguous_count": int((group["ambiguous_intrabar"] == "yes").sum()),
        "win_rate_pct": float(wins / len(completed) * 100) if len(completed) else None,
        "avg_realized_R": _safe_mean(completed["realized_R"]),
        "median_realized_R": _safe_median(completed["realized_R"]),
        "total_realized_R": float(r_values.sum()) if not r_values.empty else None,
        "profit_factor": profit_factor,
        "statistics_status": "descriptive_only",
    }


def _empty_summary() -> dict[str, Any]:
    return {
        "engine_version": ENGINE_VERSION,
        "backtesting_version": getattr(backtesting, "__version__", "unknown"),
        "study_status": "research_only / no-results",
        "contract_count": 0,
        "filled_count": 0,
        "eligible_contract_count": 0,
        "observation_only_count": 0,
        "pending_contract_count": 0,
        "completed_trade_count": 0,
        "win_rate_eligible_count": 0,
        "win_rate_eligibility_mismatch_count": 0,
        "win_rate_guard_exclusion_count": 0,
        "unique_sample_id_count": 0,
        "missing_sample_id_count": 0,
        "duplicate_sample_id_group_count": 0,
        "duplicate_sample_id_row_count": 0,
        "duplicate_sample_id_extra_row_count": 0,
        "duplicate_contract_family_group_count": 0,
        "duplicate_contract_family_row_count": 0,
        "duplicate_contract_family_extra_row_count": 0,
        "duplicate_result_row_count": 0,
        "pre_entry_provenance_complete_count": 0,
        "pre_entry_provenance_incomplete_count": 0,
        "pre_entry_provenance_status_counts": {},
        "contract_eligibility_mismatch_count": 0,
        "event_bucket_mismatch_count": 0,
        "contract_space_bucket_mismatch_count": 0,
        "event_bucket_contract_counts": {},
        "contract_space_bucket_counts": {},
        "outcome_bucket_counts": {},
        "ordinary_non_event_completed_trade_count": 0,
        "ordinary_non_event_win_rate_pct": None,
        "ordinary_non_event_strict_space_completed_trade_count": 0,
        "ordinary_non_event_strict_space_win_rate_pct": None,
        "ordinary_non_event_strict_space_statistics_status": "not-computable_no-results",
        "ambiguous_count": 0,
        "unique_lineage_count": 0,
        "missing_lineage_count": 0,
        "shared_lineage_group_count": 0,
        "shared_lineage_row_count": 0,
        "cross_pattern_lineage_group_count": 0,
        "unique_market_context_count": 0,
        "missing_market_context_count": 0,
        "shared_market_context_group_count": 0,
        "shared_market_context_row_count": 0,
        "exposure_overlap_group_count": 0,
        "exposure_overlap_row_count": 0,
        "independence_status": "no-results",
        "independence_adjusted_win_rate_pct": None,
        "independence_statistics_status": "not-computable_no-results",
        "win_rate_pct": None,
        "realized_R_distribution": None,
        "limitations": [
            "no results; win rate is not computable",
            "empty summary is descriptive only and does not create a denominator",
        ],
        "groups": [],
    }


def _recompute_derived_buckets(frame: pd.DataFrame) -> None:
    for column in _STRATIFICATION_COLUMNS:
        if column not in frame:
            frame[column] = ""
    if "event_context" not in frame:
        frame["event_context"] = ""

    derived_event_bucket = _as_text_series(frame["event_context"]).map(_event_bucket)
    if "event_bucket" in frame:
        declared_event_bucket = _as_text_series(frame["event_bucket"]).str.casefold()
        event_bucket_mismatch = declared_event_bucket.ne("") & declared_event_bucket.ne(
            derived_event_bucket.str.casefold()
        )
    else:
        event_bucket_mismatch = pd.Series(False, index=frame.index, dtype="bool")
    frame["event_bucket"] = derived_event_bucket
    frame.attrs["event_bucket_mismatch_count"] = int(event_bucket_mismatch.sum())

    if "space_status" not in frame:
        frame["space_status"] = ""
    if "pre_entry_space_R" not in frame:
        frame["pre_entry_space_R"] = None
    frame["pre_entry_space_R"] = pd.to_numeric(frame["pre_entry_space_R"], errors="coerce")
    derived_space_bucket = pd.Series(
        [
            _contract_space_bucket(status, space_r)
            for status, space_r in zip(frame["space_status"], frame["pre_entry_space_R"])
        ],
        index=frame.index,
        dtype="object",
    )
    if "contract_space_bucket" in frame:
        declared_space_bucket = _as_text_series(frame["contract_space_bucket"]).str.casefold()
        space_bucket_mismatch = declared_space_bucket.ne("") & declared_space_bucket.ne(
            derived_space_bucket.str.casefold()
        )
    else:
        space_bucket_mismatch = pd.Series(False, index=frame.index, dtype="bool")
    frame["contract_space_bucket"] = derived_space_bucket
    frame.attrs["contract_space_bucket_mismatch_count"] = int(space_bucket_mismatch.sum())


def _resolve_independence_status(
    *,
    duplicate_result_row_count: int,
    missing_lineage_count: int,
    shared_lineage_group_count: int,
    missing_sample_id_count: int,
    missing_market_context_count: int,
    shared_market_context_group_count: int,
    exposure_overlap_group_count: int,
    wins: int,
    completed_count: int,
) -> tuple[str, float | None, str]:
    checks = (
        (
            duplicate_result_row_count,
            "duplicate_result_rows_present",
            "not-computable_duplicate_result_rows",
        ),
        (missing_lineage_count, "missing_lineage", "not-computable_missing_lineage"),
        (
            shared_lineage_group_count,
            "dependent_lineage_rows_present",
            "not-computable_shared_lineage",
        ),
        (
            missing_sample_id_count,
            "missing_sample_identity",
            "not-computable_missing_sample_identity",
        ),
        (
            missing_market_context_count,
            "missing_market_context",
            "not-computable_missing_market_context",
        ),
        (
            shared_market_context_group_count,
            "shared_market_context_rows_present",
            "not-computable_shared_market_context",
        ),
        (
            exposure_overlap_group_count,
            "overlapping_symbol_exposure",
            "not-computable_overlapping_exposure",
        ),
    )
    for count, status, stats_status in checks:
        if count:
            return status, None, stats_status
    adjusted_rate = float(wins / completed_count * 100) if completed_count else None
    return "unique_lineage_only", adjusted_rate, "descriptive_unique_lineage_only"


def build_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Build descriptive results without promoting them to validated evidence."""

    frame = pd.DataFrame(results)
    if frame.empty:
        return _empty_summary()

    frame = _prepare_result_frame(frame)
    _recompute_derived_buckets(frame)

    completed_mask = _completed_trade_mask(frame)
    completed = frame[completed_mask]
    r_values = pd.to_numeric(completed["realized_R"], errors="coerce").dropna()
    wins = int((completed["trade_result"] == "win").sum())

    lineage_values = frame["_lineage_key"]
    nonempty_lineages = lineage_values[lineage_values != ""]
    lineage_counts = nonempty_lineages.value_counts()
    shared_lineages = lineage_counts[lineage_counts > 1]
    lineage_frame = frame.loc[lineage_values != "", ["_lineage_key", "primary_pattern"]]
    pattern_counts = (
        lineage_frame.groupby("_lineage_key")["primary_pattern"].nunique()
        if not lineage_frame.empty
        else pd.Series(dtype="int64")
    )
    cross_pattern_lineages = pattern_counts[pattern_counts > 1]

    missing_lineage_count = int((lineage_values == "").sum())
    unique_lineage_count = int(nonempty_lineages.nunique())
    shared_lineage_group_count = int(len(shared_lineages))
    shared_lineage_row_count = int(shared_lineages.sum()) if shared_lineages.size else 0

    sample_id_values = frame["_sample_id_key"]
    unique_sample_id_count = int(sample_id_values[sample_id_values != ""].nunique())
    missing_sample_id_count = int((sample_id_values == "").sum())
    duplicate_result_row_count = int(frame["_duplicate_result_row"].sum())

    market_context_values = frame["_market_context_key"]
    nonempty_market_contexts = market_context_values[market_context_values != ""]
    market_context_counts = nonempty_market_contexts.value_counts()
    shared_market_contexts = market_context_counts[market_context_counts > 1]
    unique_market_context_count = int(nonempty_market_contexts.nunique())
    missing_market_context_count = int((market_context_values == "").sum())
    shared_market_context_group_count = int(len(shared_market_contexts))
    shared_market_context_row_count = (
        int(shared_market_contexts.sum()) if shared_market_contexts.size else 0
    )
    exposure_overlap_group_count = int(frame.attrs.get("exposure_overlap_group_count", 0))
    exposure_overlap_row_count = int(frame.attrs.get("exposure_overlap_row_count", 0))

    independence_status, independence_adjusted_win_rate, independence_statistics_status = (
        _resolve_independence_status(
            duplicate_result_row_count=duplicate_result_row_count,
            missing_lineage_count=missing_lineage_count,
            shared_lineage_group_count=shared_lineage_group_count,
            missing_sample_id_count=missing_sample_id_count,
            missing_market_context_count=missing_market_context_count,
            shared_market_context_group_count=shared_market_context_group_count,
            exposure_overlap_group_count=exposure_overlap_group_count,
            wins=wins,
            completed_count=len(completed),
        )
    )

    ordinary_rows_mask = frame["event_bucket"].eq("ordinary_non_event")
    ordinary_completed = frame[ordinary_rows_mask & completed_mask]
    ordinary_strict_completed = frame[
        ordinary_rows_mask & frame["contract_space_bucket"].eq("strict_ge_1R") & completed_mask
    ]
    ordinary_wins = int((ordinary_completed["trade_result"] == "win").sum())
    ordinary_strict_wins = int((ordinary_strict_completed["trade_result"] == "win").sum())

    group_columns = [
        "primary_pattern",
        "internal_label",
        "direction",
        *_STRATIFICATION_COLUMNS,
        "market_context_id",
        "event_bucket",
        "contract_space_bucket",
        "order_branch",
    ]
    groups = [
        _aggregate_group(group, completed_mask.loc[group.index])
        for _, group in frame.groupby(group_columns, dropna=False, sort=True)
    ]

    return {
        "engine_version": ENGINE_VERSION,
        "backtesting_version": getattr(backtesting, "__version__", "unknown"),
        "study_status": "research_only / descriptive_only / not-validated",
        "contract_count": int(len(frame)),
        "filled_count": int((frame["fill_status"] == "filled").sum()),
        "eligible_contract_count": int((frame["contract_eligibility"] == "eligible").sum()),
        "observation_only_count": int((frame["contract_eligibility"] == "observation_only").sum()),
        "pending_contract_count": int((frame["contract_eligibility"] == "pending").sum()),
        "completed_trade_count": int(len(completed)),
        "win_rate_eligible_count": int((frame["win_rate_eligible"] == "yes").sum()),
        "win_rate_eligibility_mismatch_count": int(
            (frame["trade_result"].isin(TRADE_RESULTS) != frame["win_rate_eligible"].eq("yes")).sum()
        ),
        "win_rate_guard_exclusion_count": int(
            ((frame["win_rate_eligible"] == "yes") & ~completed_mask).sum()
        ),
        "unique_sample_id_count": unique_sample_id_count,
        "missing_sample_id_count": missing_sample_id_count,
        "duplicate_sample_id_group_count": int(frame.attrs.get("sample_id_group_count", 0)),
        "duplicate_sample_id_row_count": int(frame.attrs.get("sample_id_row_count", 0)),
        "duplicate_sample_id_extra_row_count": int(frame.attrs.get("sample_id_extra_count", 0)),
        "duplicate_contract_family_group_count": int(
            frame.attrs.get("contract_family_group_count", 0)
        ),
        "duplicate_contract_family_row_count": int(
            frame.attrs.get("contract_family_row_count", 0)
        ),
        "duplicate_contract_family_extra_row_count": int(
            frame.attrs.get("contract_family_extra_count", 0)
        ),
        "duplicate_result_row_count": duplicate_result_row_count,
        "pre_entry_provenance_complete_count": int(
            (frame["pre_entry_provenance_status"] == "complete").sum()
        ),
        "pre_entry_provenance_incomplete_count": int(
            (frame["pre_entry_provenance_status"] == "incomplete").sum()
        ),
        "pre_entry_provenance_status_counts": {
            str(key): int(value)
            for key, value in frame["pre_entry_provenance_status"]
            .value_counts(dropna=False)
            .items()
        },
        "contract_eligibility_mismatch_count": int(
            frame.attrs.get("contract_eligibility_mismatch_count", 0)
        ),
        "event_bucket_mismatch_count": int(frame.attrs.get("event_bucket_mismatch_count", 0)),
        "contract_space_bucket_mismatch_count": int(
            frame.attrs.get("contract_space_bucket_mismatch_count", 0)
        ),
        "event_bucket_contract_counts": {
            str(key): int(value)
            for key, value in frame["event_bucket"].value_counts(dropna=False).items()
        },
        "contract_space_bucket_counts": {
            str(key): int(value)
            for key, value in frame["contract_space_bucket"].value_counts(dropna=False).items()
        },
        "outcome_bucket_counts": {
            str(key): int(value)
            for key, value in _outcome_bucket_series(frame, completed_mask)
            .value_counts(dropna=False)
            .items()
        },
        "ordinary_non_event_completed_trade_count": int(len(ordinary_completed)),
        "ordinary_non_event_win_rate_pct": (
            float(ordinary_wins / len(ordinary_completed) * 100)
            if len(ordinary_completed)
            else None
        ),
        "ordinary_non_event_strict_space_completed_trade_count": int(
            len(ordinary_strict_completed)
        ),
        "ordinary_non_event_strict_space_win_rate_pct": (
            float(ordinary_strict_wins / len(ordinary_strict_completed) * 100)
            if len(ordinary_strict_completed)
            else None
        ),
        "ordinary_non_event_strict_space_statistics_status": (
            "descriptive_only"
            if len(ordinary_strict_completed)
            else "not-computable_no-completed-trades"
        ),
        "unique_lineage_count": unique_lineage_count,
        "missing_lineage_count": missing_lineage_count,
        "shared_lineage_group_count": shared_lineage_group_count,
        "shared_lineage_row_count": shared_lineage_row_count,
        "cross_pattern_lineage_group_count": int(len(cross_pattern_lineages)),
        "unique_market_context_count": unique_market_context_count,
        "missing_market_context_count": missing_market_context_count,
        "shared_market_context_group_count": shared_market_context_group_count,
        "shared_market_context_row_count": shared_market_context_row_count,
        "exposure_overlap_group_count": exposure_overlap_group_count,
        "exposure_overlap_row_count": exposure_overlap_row_count,
        "independence_status": independence_status,
        "independence_adjusted_win_rate_pct": independence_adjusted_win_rate,
        "independence_statistics_status": independence_statistics_status,
        "ambiguous_count": int((frame["ambiguous_intrabar"] == "yes").sum()),
        "win_rate_pct": float(wins / len(completed) * 100) if len(completed) else None,
        "realized_R_distribution": (
            {
                "mean": float(r_values.mean()),
                "median": float(r_values.median()),
                "min": float(r_values.min()),
                "max": float(r_values.max()),
            }
            if not r_values.empty
            else None
        ),
        "groups": groups,
        "limitations": list(_SUMMARY_LIMITATIONS),
    }
