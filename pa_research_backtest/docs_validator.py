"""Cross-platform read-only documentation, index, intake, and contract validator.

Mirrors the core contract, link, index, intake, and boundary checks of
``scripts/validate_pa_research_docs.ps1`` natively in Python so validation
works identically on macOS, Linux, and Windows without requiring PowerShell.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
import math
import os
from pathlib import Path
import re
from typing import Iterable, Mapping

from .contracts import (
    ENGINE_VERSION,
    H_L_LABELS,
    REQUIRED_CONTRACT_COLUMNS,
    SUPPORTED_DIRECTIONS,
    SUPPORTED_EMA_SLOPES,
    SUPPORTED_GAP_POLICIES,
    SUPPORTED_H_L_EMA_GATES,
    SUPPORTED_LABELS,
    SUPPORTED_META_CONFLUENCE,
    SUPPORTED_ORDER_BRANCHES,
    SUPPORTED_PATTERNS,
    SUPPORTED_SPACE_STATUSES,
    THIRD_PUSH_LABELS,
)


_PANDAS_MISSING_TOKENS = frozenset(
    {
        "",
        "#N/A",
        "#N/A N/A",
        "#NA",
        "-1.#IND",
        "-1.#QNAN",
        "-NaN",
        "-nan",
        "1.#IND",
        "1.#QNAN",
        "<NA>",
        "N/A",
        "NA",
        "NULL",
        "NaN",
        "None",
        "n/a",
        "nan",
        "null",
    }
)
_EXCLUDED_INVENTORY_PARTS = frozenset({".git", ".codex", ".venv", "node_modules", "__pycache__"})
_RESERVED_TX_LOG_DIRS = frozenset({"journal", "trade_log", "transaction", "ledger"})
_PERSISTED_REPLAY_ARTIFACTS = frozenset({"results.csv", "summary.json", "run_metadata.json"})

_HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|$)", re.DOTALL)
_MARKDOWN_LINK_RE = re.compile(
    r"(?<!\!)\[[^\]]*\]\(([^)\r\n]+)\)|!\[[^\]]*\]\(([^)\r\n]+)\)"
)
_EXTERNAL_SCHEME_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.IGNORECASE)
_PROMOTED_STATUS_RE = re.compile(
    r"^\s*(?:trade_state|handoff_status|research_state)\s*:\s*(?:authorized|ready_for_system|validated)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_NON_CANONICAL_CONDITIONAL_RE = re.compile(
    r"(?<![\w-])research_positive\s*/\s*conditional(?![\w-])",
    re.IGNORECASE,
)
_NON_PORTABLE_PATH_RE = re.compile(
    r"C:\\Users\\lwang\\Documents\\Codex\\worktrees\\trading|\.local/research/replay|current checkout",
    re.IGNORECASE,
)
_LEGACY_PARENT_STATE_RE = re.compile(
    r"parent_state\s*:\s*(?:trend\s*/\s*range|trend\s*/\s*channel|bull_trend\s*/\s*bear_trend)",
    re.IGNORECASE,
)
_LEGACY_ACTIVE_PATTERN_RE = re.compile(r"BOP-ABC|same_contract_stop", re.IGNORECASE)
_LEGACY_ORDER_BRANCH_RE = re.compile(
    r"^\s*order_branch:\s*(?:stop|stop-limit|limit-retest|market-close|reverse-stop|observation-only)\b",
    re.IGNORECASE | re.MULTILINE,
)
_POST_OUTCOME_FIELD_RE = re.compile(
    r"^\s*(?:entry_price|entry_date|exit_price|exit_date|exit_reason|bars_held|"
    r"fill_status|trade_result|realized_R|win_rate_eligible|path_result|"
    r"first_obstacle_hit|ambiguous_intrabar|gap_adjustment|evidence_status)\s*:",
    re.IGNORECASE | re.MULTILINE,
)
_SELECTION_OUTCOME_TABLE_RE = re.compile(
    r"^\s*\|[^\r\n]*(?:完成成交|是否成交|胜负|胜率)[^\r\n]*实现\s*R[^\r\n]*\|",
    re.IGNORECASE | re.MULTILINE,
)
_META_SPLIT_RE = re.compile(r"[;,|+]")

_CANONICAL_INDEXES = (
    "README.md",
    "docs/README.md",
    "research/README.md",
    "research/backtesting/README.md",
    "patterns/README.md",
    "foundations/README.md",
    "strategy/README.md",
)
_CORE_BOUNDARY_TOKENS = (
    "PA Research only",
    "no-new-positive",
    "validated win-rate: not-computable",
    "60%",
    ENGINE_VERSION,
    "不是 Codex Trading 生产规则",
    "量化扫描器",
    "Execution Agent",
)
_BACKTESTING_EXECUTABLES = (
    "scripts/pa_research_backtest.py",
    "pa_source_binding.py",
    "pa_research_backtest/engine.py",
    "scripts/render_pa_blind_daily_batch_bound.py",
    "scripts/validate_pa_research_artifact.py",
)
_SCHEMA_CANONICAL_TOKENS = (
    "document_maturity: provisional",
    "chart_scope: full / partial / unavailable",
    "a_leg_quality: strong / ordinary / unclear / event_driven",
    "b_leg_class: controlled / controlled_late / deep_but_late_controlled / uncontrolled / range_like / unclear",
    "special_subtype: ordinary / deep_late_controlled_B / bull_flag / earnings_driven / event_driven / gap_reprice / none",
    "b_leg_location:",
    "direction: long / short / no_valid_direction",
    "internal_label: H1 / H2 / L1 / L2 / H3 / L3 / none / pending",
    "event_bucket:",
    "win_rate_eligible:",
    "pre_entry_provenance_status:",
    "pre_entry_provenance_missing_fields:",
    "planned_entry_trigger:",
    "first_obstacle_hit:",
    "max_hold_bars",
    "lineage_id:",
    "market_context_id:",
    "duplicate_result",
    "price_file_sha256",
    "backtesting_version",
    "python_version",
    "engine_source_sha256",
    "results_file_sha256",
    "summary_provenance",
    "contract_eligibility_mismatch_count",
    "event_bucket_mismatch_count",
    "contract_space_bucket_mismatch_count",
    "bop_state: acceptance_watch / ordinary_pullback / failed_breakout / gap_event / bull_flag_continuation / not_applicable",
    "evidence_status: comparable / excluded / excluded_incomplete_horizon / excluded_ambiguous / observation_only / not-a-trade",
    "order_branch: stop_confirmation / limit_retest / market_close / stop_limit / observation_only",
    "gap_policy: accept_open / skip / flag_only / not_applicable",
    "gate_result:",
    "contract_scope:",
)

_ABC_BOP_INTAKE_COLUMNS = (
    "intake_id",
    "symbol",
    "source_case",
    "decision_date",
    "direction",
    "primary_pattern",
    "internal_label",
    "contract_branch",
    "intake_state",
    "contract_frozen",
    "event_state",
    "trigger_evidence",
    "structural_stop_evidence",
    "first_obstacle_evidence",
    "space_evidence",
    "lineage_evidence",
    "missing_fields",
    "freeze_recommendation",
)
_BOP_INTAKE_COLUMNS = (
    "intake_id",
    "symbol",
    "source_case",
    "decision_date",
    "direction",
    "classification",
    "bop_state",
    "old_boundary_evidence",
    "breakout_acceptance_evidence",
    "retest_class",
    "role_reversal_evidence",
    "order_branch",
    "intake_state",
    "contract_frozen",
    "event_state",
    "first_obstacle_evidence",
    "space_evidence",
    "lineage_evidence",
    "missing_fields",
    "freeze_recommendation",
)

_POST_OUTCOME_COLUMNS = frozenset(
    {
        "entry_price",
        "entry_date",
        "exit_price",
        "exit_date",
        "exit_reason",
        "bars_held",
        "fill_status",
        "trade_result",
        "realized_R",
        "win_rate_eligible",
        "path_result",
        "first_obstacle_hit",
        "ambiguous_intrabar",
        "gap_adjustment",
        "evidence_status",
    }
)
_REQUIRED_NONEMPTY_CONTRACT_COLUMNS = tuple(sorted(REQUIRED_CONTRACT_COLUMNS - {"entry_trigger"}))
_ALLOWED_A_LEG_QUALITIES = frozenset(
    {"strong", "ordinary", "unclear", "event_driven", "strong_A", "ordinary_A"}
)
_ALLOWED_B_LEG_CLASSES = frozenset(
    {
        "controlled",
        "controlled_late",
        "deep_but_late_controlled",
        "uncontrolled",
        "range_like",
        "unclear",
        "controlled_B",
        "deep_late_controlled_B",
    }
)
_ALLOWED_CONTRACT_STATES = frozenset({"", "frozen_pre_outcome"})
_ALLOWED_SPACE_STATUSES_LOWER = frozenset(item.lower() for item in SUPPORTED_SPACE_STATUSES)


def _trimmed(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in _PANDAS_MISSING_TOKENS else text


def _parse_finite(value: object) -> float | None:
    text = _trimmed(value)
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _is_valid_date(value: object) -> bool:
    text = _trimmed(value)
    if not text:
        return False
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            datetime.strptime(text[:10], fmt)
            return True
        except ValueError:
            continue
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _strip_html_comments(text: str) -> str:
    return _HTML_COMMENT_RE.sub("", text)


def _is_excluded(relative_parts: tuple[str, ...]) -> bool:
    return any(part.casefold() in _EXCLUDED_INVENTORY_PARTS for part in relative_parts)


def _resolve_local_links(
    repo_root: Path, source_path: Path, content: str, errors: list[str] | None = None
) -> tuple[list[Path], int]:
    resolved_paths: list[Path] = []
    inspected = 0
    for match in _MARKDOWN_LINK_RE.finditer(content):
        raw_target = match.group(1) if match.group(1) is not None else match.group(2)
        inspected += 1
        target = raw_target.strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1]
        if not target or target.startswith("#") or _EXTERNAL_SCHEME_RE.match(target):
            continue
        target = target.split("#", 1)[0].split("?", 1)[0].strip()
        if not target:
            continue
        if Path(target).is_absolute() or (len(target) >= 2 and target[1] == ":"):
            if errors is not None:
                errors.append(f"{source_path} -> absolute local link: {raw_target}")
            continue
        resolved = (source_path.parent / target).resolve()
        try:
            resolved.relative_to(repo_root)
        except ValueError:
            if errors is not None:
                errors.append(f"{source_path} -> link escapes repository: {raw_target}")
            continue
        if not resolved.exists():
            if errors is not None:
                errors.append(f"{source_path} -> missing local link: {raw_target}")
            continue
        resolved_paths.append(resolved)
    return resolved_paths, inspected


def _validate_intake_source_case(
    repo_root: Path,
    row: Mapping[str, str],
    intake_id: str,
    schema_label: str,
    errors: list[str],
) -> None:
    source_case = _trimmed(row.get("source_case"))
    if not source_case:
        return
    if "\\" in source_case or Path(source_case).is_absolute() or ".." in source_case.split("/"):
        errors.append(f"{schema_label} intake row source_case escapes repository: {intake_id}")
        return
    source_path = (repo_root / source_case).resolve()
    try:
        source_path.relative_to(repo_root)
    except ValueError:
        errors.append(f"{schema_label} intake row source_case escapes repository: {intake_id}")
        return
    if not source_path.is_file():
        errors.append(f"{schema_label} intake row source_case does not exist: {intake_id}")
        return
    if source_path.suffix.lower() != ".md":
        errors.append(f"{schema_label} intake row source_case is not a Markdown file: {intake_id}")
        return

    active_content = _strip_html_comments(_read_text(source_path))
    symbol = _trimmed(row.get("symbol"))
    date_value = _trimmed(row.get("decision_date"))
    escaped_symbol = re.escape(symbol)
    ticker_pattern = rf"(?<![A-Za-z0-9_])(?:US\.)?{escaped_symbol}(?![A-Za-z0-9_])"
    date_pattern = rf"(?<!\d){re.escape(date_value)}(?!\d)"
    h1_pattern = rf"(?im)^[ \t]*#(?!#)[ \t]+.*{ticker_pattern}"
    symbol_field_pattern = (
        rf"(?im)^[ \t]*(?:[-*][ \t]*)?(?:symbol|instrument|ticker|标的)[ \t]*[:：][ \t]*.*{ticker_pattern}"
    )

    if not re.search(date_pattern, active_content):
        errors.append(
            f"{schema_label} intake row source_case is missing exact decision_date '{date_value}': {intake_id}"
        )
    if not (re.search(h1_pattern, active_content) or re.search(symbol_field_pattern, active_content)):
        errors.append(
            f"{schema_label} intake row source_case is missing ticker '{symbol}' "
            f"in an active level-1 heading or explicit symbol field: {intake_id}"
        )


def _validate_intake_csvs(repo_root: Path, errors: list[str]) -> None:
    seen_intake_ids: dict[str, set[str]] = {}

    specs = (
        ("ABC/BOP", "research/backtesting/abc_bop_contract_intake_2026-08-28.csv", _ABC_BOP_INTAKE_COLUMNS),
        ("BOP", "research/backtesting/bop_contract_intake_2026-08-28.csv", _BOP_INTAKE_COLUMNS),
    )
    for label, rel_path, required_columns in specs:
        path = repo_root / rel_path
        if not path.is_file():
            continue
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            fieldnames = list(reader.fieldnames or [])
            rows = list(reader)
        if not rows:
            errors.append(f"{label} intake CSV has no rows")
            continue
        if len(fieldnames) != len(required_columns):
            errors.append(f"{label} intake CSV schema column count mismatch")
        for column in required_columns:
            if column not in fieldnames:
                errors.append(f"missing {label} intake column '{column}'")
        if "sample_id" in fieldnames:
            errors.append(f"{label} intake CSV must use intake_id, not sample_id")

        for row in rows:
            intake_id = _trimmed(row.get("intake_id"))
            for column in required_columns:
                if not _trimmed(row.get(column)):
                    errors.append(f"{label} intake row missing required value '{column}': {intake_id}")
            if intake_id:
                seen_intake_ids.setdefault(intake_id, set()).add(path.name)
            _validate_intake_source_case(repo_root, row, intake_id, label, errors)

            direction = _trimmed(row.get("direction")).lower()
            if direction not in SUPPORTED_DIRECTIONS:
                errors.append(f"{label} intake row has invalid direction: {intake_id}")
            if not _is_valid_date(row.get("decision_date")):
                errors.append(f"{label} intake row has invalid decision_date: {intake_id}")
            if _trimmed(row.get("contract_frozen")) != "no":
                errors.append(f"{label} intake row is not marked contract_frozen=no: {intake_id}")

            if label == "ABC/BOP":
                pattern = _trimmed(row.get("primary_pattern")).upper()
                if pattern not in {"ABC_CONT", "BOP"}:
                    errors.append(f"ABC/BOP intake row has invalid primary_pattern: {intake_id}")
                if pattern == "BOP" and _trimmed(row.get("internal_label")).lower() != "none":
                    errors.append(f"ABC/BOP intake BOP row must use internal_label=none: {intake_id}")
            else:
                if (
                    _trimmed(row.get("retest_class")) == "multi-day"
                    or _trimmed(row.get("classification")) == "multi_day_bop_positive"
                ):
                    errors.append(
                        f"BOP intake row claims a multi-day positive without a frozen contract: {intake_id}"
                    )

    for intake_id, files in sorted(seen_intake_ids.items()):
        if len(files) > 1:
            joined = ", ".join(sorted(files))
            errors.append(f"duplicate intake_id across intake CSVs: {intake_id} [{joined}]")


def _validate_frozen_contracts(repo_root: Path, errors: list[str]) -> None:
    backtesting_dir = repo_root / "research" / "backtesting"
    if not backtesting_dir.is_dir():
        return
    contract_files = sorted(
        path
        for path in backtesting_dir.glob("*contracts*.csv")
        if path.is_file() and path.name != "contracts.example.csv"
    )
    sample_id_counts: dict[str, int] = {}
    family_counts: dict[str, int] = {}

    for path in contract_files:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            columns = list(reader.fieldnames or [])
            rows = list(reader)
        if not rows:
            errors.append(f"frozen contract CSV has no rows: {path.name}")
            continue
        for column in columns:
            if column in _POST_OUTCOME_COLUMNS:
                errors.append(
                    f"post-outcome column is not allowed in frozen contract CSV: {path.name} / {column}"
                )
        missing_columns = [col for col in sorted(REQUIRED_CONTRACT_COLUMNS) if col not in columns]
        for column in missing_columns:
            errors.append(f"missing frozen contract column '{column}': {path.name}")
        if missing_columns:
            continue

        for row in rows:
            _validate_single_contract_row(
                path.name, columns, row, sample_id_counts, family_counts, errors
            )

    for key, count in sorted(sample_id_counts.items()):
        if count > 1:
            errors.append(f"duplicate frozen sample_id across contract CSVs: {key}")
    for key, count in sorted(family_counts.items()):
        if count > 1:
            errors.append(f"duplicate frozen contract family across contract CSVs: {key}")


def _validate_single_contract_row(
    filename: str,
    columns: list[str],
    row: Mapping[str, str],
    sample_id_counts: dict[str, int],
    family_counts: dict[str, int],
    errors: list[str],
) -> None:
    sample_id = _trimmed(row.get("sample_id"))
    symbol = _trimmed(row.get("symbol"))
    decision_date = _trimmed(row.get("decision_date"))
    direction = _trimmed(row.get("direction")).lower()
    raw_pattern = _trimmed(row.get("primary_pattern")).upper()
    primary_pattern = "other" if raw_pattern == "OTHER" else raw_pattern
    raw_label = _trimmed(row.get("internal_label")).upper()
    internal_label = {"NONE": "none", "PENDING": "pending"}.get(raw_label, raw_label)
    lineage_id = _trimmed(row.get("lineage_id"))
    order_branch = _trimmed(row.get("order_branch")).lower()
    gap_policy = _trimmed(row.get("gap_policy")).lower()
    label_source = _trimmed(row.get("label_source")).lower()
    daily_context_window = _trimmed(row.get("daily_context_window")).lower()
    major_review = _trimmed(row.get("major_high_low_review")).lower()
    ema_review = _trimmed(row.get("ema20_50_200_review")).lower()
    event_context = _trimmed(row.get("event_context"))
    contract_frozen = _trimmed(row.get("contract_frozen")).lower()
    space_status = _trimmed(row.get("space_status"))
    space_status_lower = space_status.lower()
    ema20_slope = _trimmed(row.get("daily_ema20_slope")).lower()
    ema50_slope = _trimmed(row.get("daily_ema50_slope")).lower()
    ema_gate = _trimmed(row.get("h_l_ema_slope_gate")).lower()
    pullback_location = _trimmed(row.get("h_l_pullback_location"))
    meta_confluence = _trimmed(row.get("meta_confluence")).lower()
    a_leg_quality = _trimmed(row.get("a_leg_quality"))
    b_leg_class = _trimmed(row.get("b_leg_class"))
    contract_state = _trimmed(row.get("contract_state")).lower()

    tag = f"{filename} / {sample_id}"
    for column in _REQUIRED_NONEMPTY_CONTRACT_COLUMNS:
        if not _trimmed(row.get(column)):
            errors.append(f"frozen contract row missing required value '{column}': {tag}")
    if contract_frozen != "yes":
        errors.append(f"non-frozen row in frozen contract CSV: {tag}")
    if not sample_id or not symbol or not decision_date:
        errors.append(f"frozen contract row missing identity field: {tag}")
    if not _is_valid_date(decision_date):
        errors.append(f"frozen contract row has invalid decision_date: {tag}")
    if direction not in SUPPORTED_DIRECTIONS:
        errors.append(f"frozen contract row has invalid direction: {tag}")
    if primary_pattern not in SUPPORTED_PATTERNS:
        errors.append(f"frozen contract row has invalid primary_pattern: {tag}")
    if internal_label not in SUPPORTED_LABELS:
        errors.append(f"frozen contract row has invalid internal_label: {tag}")
    if not lineage_id:
        errors.append(f"frozen contract row missing lineage_id: {tag}")
    if not event_context:
        errors.append(f"frozen contract row missing event_context: {tag}")
    if "a_leg_quality" in columns and a_leg_quality and a_leg_quality not in _ALLOWED_A_LEG_QUALITIES:
        errors.append(
            f"frozen contract row has invalid a_leg_quality (canonical or registered historical alias required): {tag}"
        )
    if "b_leg_class" in columns and b_leg_class and b_leg_class not in _ALLOWED_B_LEG_CLASSES:
        errors.append(
            f"frozen contract row has invalid b_leg_class (canonical or registered historical alias required): {tag}"
        )
    if order_branch not in SUPPORTED_ORDER_BRANCHES:
        errors.append(f"frozen contract row has invalid order_branch: {tag}")
    if gap_policy not in SUPPORTED_GAP_POLICIES:
        errors.append(f"frozen contract row has invalid gap_policy: {tag}")
    elif order_branch == "market_close" and gap_policy != "not_applicable":
        errors.append(f"market_close requires gap_policy=not_applicable: {tag}")
    elif order_branch != "market_close" and gap_policy == "not_applicable":
        errors.append(f"non-market-close branch cannot use gap_policy=not_applicable: {tag}")
    if label_source != "human_chart_review":
        errors.append(f"frozen contract row has invalid label_source: {tag}")
    if daily_context_window != ">=2y":
        errors.append(f"frozen contract row requires daily_context_window=>=2y: {tag}")
    if major_review != "complete":
        errors.append(f"frozen contract row requires major_high_low_review=complete: {tag}")
    if ema_review != "complete":
        errors.append(f"frozen contract row requires ema20_50_200_review=complete: {tag}")

    numeric_values: dict[str, float] = {}
    for field in ("structural_stop", "first_obstacle", "target_price"):
        parsed = _parse_finite(row.get(field))
        if parsed is None:
            errors.append(f"frozen contract row has non-finite {field}: {tag}")
        else:
            numeric_values[field] = parsed

    entry_text = _trimmed(row.get("entry_trigger"))
    entry_ref: float | None = None
    if order_branch != "market_close" and not entry_text:
        errors.append(f"non-market-close branch requires entry_trigger: {tag}")
    elif entry_text:
        entry_ref = _parse_finite(entry_text)
        if entry_ref is None:
            errors.append(f"frozen contract row has non-finite entry_trigger: {tag}")

    max_hold = _parse_finite(row.get("max_hold_bars"))
    if max_hold is None or max_hold < 1 or max_hold != math.trunc(max_hold):
        errors.append(f"frozen contract row has invalid max_hold_bars: {tag}")

    if entry_ref is not None and len(numeric_values) == 3:
        if direction == "long":
            if numeric_values["structural_stop"] >= entry_ref:
                errors.append(f"long structural_stop must be below entry reference: {tag}")
            if numeric_values["first_obstacle"] <= entry_ref:
                errors.append(f"long first_obstacle must be above entry reference: {tag}")
            if numeric_values["target_price"] <= entry_ref:
                errors.append(f"long target_price must be above entry reference: {tag}")
        elif direction == "short":
            if numeric_values["structural_stop"] <= entry_ref:
                errors.append(f"short structural_stop must be above entry reference: {tag}")
            if numeric_values["first_obstacle"] >= entry_ref:
                errors.append(f"short first_obstacle must be below entry reference: {tag}")
            if numeric_values["target_price"] >= entry_ref:
                errors.append(f"short target_price must be below entry reference: {tag}")

    if space_status and space_status_lower not in _ALLOWED_SPACE_STATUSES_LOWER:
        errors.append(f"frozen contract row has invalid space_status: {tag}")
    if contract_state not in _ALLOWED_CONTRACT_STATES:
        errors.append(f"frozen contract row has invalid contract_state: {tag}")
    space_text = _trimmed(row.get("pre_entry_space_R"))
    space_val = _parse_finite(space_text) if space_text else None
    if space_text and space_val is None:
        errors.append(f"frozen contract row has non-finite pre_entry_space_R: {tag}")
    if space_status_lower in {"strict_ge_1r", "clearly_positive", "blocked"} and space_val is None:
        errors.append(f"explicit space_status requires pre_entry_space_R: {tag}")
    if space_status_lower in {"strict_ge_1r", "clearly_positive"} and space_val is not None and space_val < 1:
        errors.append(f"strict space_status is below 1R: {tag}")
    if space_status_lower == "blocked" and space_val is not None and space_val > 0:
        errors.append(f"blocked space_status is above 0R: {tag}")

    if internal_label in {"H1", "H2"} and direction != "long":
        errors.append(f"H1/H2 direction mismatch: {tag}")
    if internal_label in {"L1", "L2"} and direction != "short":
        errors.append(f"L1/L2 direction mismatch: {tag}")
    if internal_label == "H3" and (direction != "long" or primary_pattern != "H3_L3"):
        errors.append(f"H3 requires long direction and H3_L3 pattern: {tag}")
    if internal_label == "L3" and (direction != "short" or primary_pattern != "H3_L3"):
        errors.append(f"L3 requires short direction and H3_L3 pattern: {tag}")
    if internal_label in THIRD_PUSH_LABELS and ema_gate != "not_applicable":
        errors.append(f"H3/L3 requires EMA gate not_applicable: {tag}")
    if ema20_slope and ema20_slope not in SUPPORTED_EMA_SLOPES:
        errors.append(f"frozen contract row has invalid daily_ema20_slope: {tag}")
    if ema50_slope and ema50_slope not in SUPPORTED_EMA_SLOPES:
        errors.append(f"frozen contract row has invalid daily_ema50_slope: {tag}")

    if internal_label in H_L_LABELS:
        if not pullback_location:
            errors.append(f"H/L row missing h_l_pullback_location: {tag}")
        if ema20_slope not in SUPPORTED_EMA_SLOPES or ema50_slope not in SUPPORTED_EMA_SLOPES:
            errors.append(f"H/L row has invalid EMA slope: {tag}")
        if ema_gate not in SUPPORTED_H_L_EMA_GATES:
            errors.append(f"H/L row has invalid EMA gate: {tag}")
        if ema_gate == "not_applicable":
            errors.append(f"H/L row cannot use EMA gate not_applicable: {tag}")
        expected_gate = "long_pass" if internal_label in {"H1", "H2"} else "short_pass"
        expected_slope = "up" if internal_label in {"H1", "H2"} else "down"
        if ema_gate in {"long_pass", "short_pass"} and ema_gate != expected_gate:
            errors.append(
                f"H/L EMA pass gate does not match internal_label direction (requires {expected_gate}): {tag}"
            )
        if ema_gate == expected_gate and (ema20_slope != expected_slope or ema50_slope != expected_slope):
            errors.append(f"EMA pass gate does not match both EMA slopes: {tag}")
        if ema_gate == "fail_flat_or_opposite" and ema20_slope == expected_slope and ema50_slope == expected_slope:
            errors.append(f"EMA fail gate has two passing slopes: {tag}")
        if ema_gate == "fail_flat_or_opposite" and "unknown" in {ema20_slope, ema50_slope}:
            errors.append(f"EMA fail gate cannot use unknown slope evidence; use pending: {tag}")
        if ema_gate == "pending" and "unknown" not in {ema20_slope, ema50_slope}:
            errors.append(f"EMA pending gate lacks unknown slope evidence: {tag}")
    elif ema_gate and ema_gate != "not_applicable":
        errors.append(f"non-H/L row must leave EMA gate blank or not_applicable: {tag}")

    if meta_confluence and meta_confluence not in SUPPORTED_META_CONFLUENCE:
        errors.append(f"frozen contract row has invalid meta_confluence: {tag}")
    if internal_label in H_L_LABELS and not meta_confluence:
        errors.append(f"H/L row missing meta_confluence: {tag}")
    if meta_confluence == "present":
        if not _trimmed(row.get("meta_zone")):
            errors.append(f"meta_confluence=present requires meta_zone: {tag}")
        components = {
            part.strip().lower()
            for part in _META_SPLIT_RE.split(_trimmed(row.get("meta_components")))
            if part.strip()
        }
        if len(components) < 2:
            errors.append(f"meta_confluence=present requires two meta_components: {tag}")

    if "historical_event_filter_not_verified" in event_context and "ordinary_non_event" in event_context:
        errors.append(f"event-unverified row is mislabeled ordinary_non_event: {tag}")
    if primary_pattern == "H1_L1" and internal_label not in {"H1", "L1"}:
        errors.append(f"H1_L1 mapping mismatch: {tag}")
    if primary_pattern == "H2_L2" and internal_label not in {"H2", "L2"}:
        errors.append(f"H2_L2 mapping mismatch: {tag}")
    if internal_label == "H3_L3":
        errors.append(f"ambiguous combined H3_L3 internal label: {tag}")
    if primary_pattern == "BOP" and internal_label in H_L_LABELS | THIRD_PUSH_LABELS:
        errors.append(f"BOP row mixes an internal PA label: {tag}")

    if sample_id:
        key = sample_id.lower()
        sample_id_counts[key] = sample_id_counts.get(key, 0) + 1
    if lineage_id:
        family_key = "|".join(
            [
                symbol.lower(),
                decision_date.lower(),
                direction,
                primary_pattern.lower(),
                internal_label.lower(),
                lineage_id.lower(),
            ]
        )
        family_counts[family_key] = family_counts.get(family_key, 0) + 1


def _validate_inventory_and_selections(repo_root: Path, errors: list[str]) -> None:
    for root_dir, dirs, files in os.walk(repo_root):
        current = Path(root_dir)
        rel_dir = current.relative_to(repo_root)
        dirs[:] = [name for name in dirs if name.casefold() not in _EXCLUDED_INVENTORY_PARTS]
        for dirname in list(dirs):
            if dirname in _RESERVED_TX_LOG_DIRS:
                rel = (rel_dir / dirname).as_posix()
                errors.append(f"reserved actual transaction-log directory is present: {rel}")
        for filename in files:
            if filename in _PERSISTED_REPLAY_ARTIFACTS:
                rel = (rel_dir / filename).as_posix()
                errors.append(
                    f"persisted replay artifact is not allowed in the current PA Research checkout: {rel}"
                )

    backtesting_dir = repo_root / "research" / "backtesting"
    if backtesting_dir.is_dir():
        for selection_file in sorted(backtesting_dir.glob("*_selection_*.md")):
            rel = selection_file.relative_to(repo_root).as_posix()
            content = _read_text(selection_file)
            if "frozen_pre_outcome" not in content.lower():
                errors.append(f"selection record missing frozen_pre_outcome status: {rel}")
            if not re.search(r"(?im)^\s*contract_scope:\s*historical_context_only\s*$", content):
                errors.append(f"selection record missing historical_context_only scope: {rel}")
            if not re.search(r"(?im)^\s*timeframes_seen:\s*Daily\s*$", content):
                errors.append(f"selection record is not explicitly Daily-only: {rel}")
            if _POST_OUTCOME_FIELD_RE.search(content):
                errors.append(f"post-outcome field leaked into selection record: {rel}")
            if re.search(r"(?im)^\s*##\s+回放与统计状态\s*$", content):
                errors.append(f"replay result section leaked into selection record: {rel}")
            if _SELECTION_OUTCOME_TABLE_RE.search(content):
                errors.append(f"post-outcome table leaked into selection record: {rel}")


def validate_repo_docs(repo_root: str | Path) -> tuple[list[str], int, int]:
    """Validate repository documentation, links, intake CSVs, and frozen contracts."""

    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"RepoRoot is not a directory: {root}")

    errors: list[str] = []
    checked_links = 0

    markdown_files = sorted(
        path
        for path in root.rglob("*.md")
        if path.is_file() and not _is_excluded(path.relative_to(root).parts)
    )

    canonical_linked: set[Path] = set()
    for rel_index in _CANONICAL_INDEXES:
        index_path = root / rel_index
        if not index_path.is_file():
            errors.append(f"missing required file: {rel_index}")
            continue
        content = _read_text(index_path)
        for token in _CORE_BOUNDARY_TOKENS:
            if token not in content:
                errors.append(f"core boundary index is missing token '{token}': {rel_index}")
        resolved, _ = _resolve_local_links(root, index_path, content)
        canonical_linked.update(resolved)

    research_root_reports = {
        path.resolve()
        for path in (root / "research").glob("*.md")
        if path.is_file() and path.name != "README.md"
    }
    linked_research_roots: set[Path] = set()

    for md_file in markdown_files:
        rel = md_file.relative_to(root).as_posix()
        content = _read_text(md_file)
        if _PROMOTED_STATUS_RE.search(content):
            errors.append(
                f"active promoted research/authorization status is not allowed in PA Research Markdown: {rel}"
            )
        if _NON_CANONICAL_CONDITIONAL_RE.search(content):
            errors.append(f"non-canonical research-positive conditional status alias: {rel}")
        if _NON_PORTABLE_PATH_RE.search(content):
            errors.append(f"non-portable Codex Trading path or checkout wording: {rel}")
        if rel.startswith(("docs/", "foundations/", "patterns/", "strategy/", "research/")):
            if _LEGACY_PARENT_STATE_RE.search(content):
                errors.append(f"non-canonical parent_state enum remains: {rel}")
        if rel.startswith(("docs/", "foundations/", "patterns/", "strategy/")):
            if _LEGACY_ACTIVE_PATTERN_RE.search(content):
                errors.append(f"legacy pattern/status token in active contract: {rel}")
            if _LEGACY_ORDER_BRANCH_RE.search(content):
                errors.append(f"legacy order_branch enum in active contract: {rel}")

        resolved_links, link_count = _resolve_local_links(root, md_file, content, errors)
        checked_links += link_count
        source_resolved = md_file.resolve()
        for target in resolved_links:
            if target != source_resolved and target in research_root_reports:
                linked_research_roots.add(target)

    schema_rel = "docs/pa_research_output_schema_v0_1_CN.md"
    schema_path = root / schema_rel
    if schema_path.is_file():
        active_schema = _strip_html_comments(_read_text(schema_path))
        for token in _SCHEMA_CANONICAL_TOKENS:
            if token not in active_schema:
                errors.append(f"missing canonical token '{token}': {schema_rel}")

    for entry in _BACKTESTING_EXECUTABLES:
        entry_path = (root / entry).resolve()
        if not entry_path.is_file():
            errors.append(f"missing required file: {entry}")
        elif entry_path not in canonical_linked:
            errors.append(f"backtesting executable entry is not referenced by a canonical index: {entry}")

    for report in sorted(research_root_reports - linked_research_roots):
        rel = report.relative_to(root).as_posix()
        errors.append(f"research root report is not referenced by another Markdown file: {rel}")

    _validate_intake_csvs(root, errors)
    _validate_frozen_contracts(root, errors)
    _validate_inventory_and_selections(root, errors)
    return errors, len(markdown_files), checked_links


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory to validate.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    errors, md_count, link_count = validate_repo_docs(args.repo_root)
    if errors:
        print(
            f"PA Research document validation failed: {len(errors)} error(s); "
            f"checked {md_count} Markdown files and inspected {link_count} link targets "
            "(external targets skipped)."
        )
        for message in errors:
            print(f"- {message}")
        return 1
    print(
        f"PA Research document validation passed: {md_count} Markdown files, "
        f"{link_count} links, canonical contracts and boundary checks OK."
    )
    print(
        "This validator is read-only documentation validation; "
        "it is not a market-data or quantitative scanner."
    )
    return 0


__all__ = ["main", "validate_repo_docs"]
