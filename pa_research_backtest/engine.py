"""Source-bound CLI and public facade for the PA Research replay adapter.

This module deliberately does not discover symbols or identify chart patterns.
It replays contracts that a human has already frozen from a chart review.
"""

from __future__ import annotations

import argparse
from io import BytesIO
import json
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
from typing import Any

import backtesting
import numpy as np
import pandas as pd

from pa_research_backtest._fs import (
    canonical_csv_sha256,
    check_output_paths as _check_output_paths,
    publish_directory_no_replace as _publish_directory_no_replace,
    sha256_bytes,
    sha256_file as _sha256_file,
)
from pa_research_backtest.contracts import (
    BacktestContract,
    COMPLETED_PATH_RESULTS,
    ContractValidationError,
    ENGINE_VERSION,
    H_L_LABELS,
    PRICE_COLUMNS,
    PRICE_COLUMN_ALIASES,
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
    TRADE_RESULTS,
    _contract_eligibility,
    _contract_space_bucket,
    _event_bucket,
    _is_finite_numeric,
    _normalise_space_status,
    _result_contract_eligibility,
    load_contracts,
    load_prices,
    validate_contract,
)
from pa_research_backtest.replay import (
    _base_result,
    _classify_protective_exit,
    _entry_bar_protective_exit,
    _find_ambiguous_bar,
    _first_entry_opportunity,
    _first_obstacle_hit,
    _space_gate,
    run_contract,
    run_contracts,
)
from pa_research_backtest.summary import (
    _aggregate_group,
    _completed_trade_mask,
    _exposure_overlap_stats,
    _outcome_bucket_series,
    _pre_entry_provenance,
    _prepare_result_frame,
    _result_economics_valid,
    build_summary,
)
from pa_source_binding import require_source_snapshot, verify_source_snapshot


def _json_default(value: Any) -> Any:
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _result_set_sha256(results: list[dict[str, Any]]) -> str:
    serialised = pd.DataFrame(results).to_csv(index=False, lineterminator="\n")
    return sha256_bytes(serialised.encode("utf-8"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay manually frozen PA Research contracts with backtesting.py."
    )
    parser.add_argument(
        "--prices",
        required=True,
        help="OHLCV CSV with Date, Open, High, Low, Close and optional Symbol/Volume",
    )
    parser.add_argument(
        "--contracts",
        required=True,
        help="Human-frozen contract CSV; see research/backtesting/README.md",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Directory for results.csv, summary.json and run_metadata.json",
    )
    parser.add_argument("--symbol", help="Required only when the price CSV has no Symbol column")
    parser.add_argument(
        "--commission",
        type=float,
        default=0.0,
        help="Per-side commission rate passed to backtesting.py",
    )
    parser.add_argument(
        "--spread",
        type=float,
        default=0.0,
        help="Spread rate passed to backtesting.py",
    )
    parser.add_argument(
        "--cash",
        type=float,
        default=1_000_000.0,
        help="Synthetic cash for one-unit research trades",
    )
    parser.add_argument("--data-source", default="user_supplied_historical_csv")
    parser.add_argument(
        "--data-status",
        default="historical",
        choices=["historical", "delayed", "live_confirmed", "incomplete"],
    )
    parser.add_argument(
        "--as-of-time",
        default=None,
        help="Optional source timestamp to preserve in run metadata",
    )
    return parser


def _build_summary_provenance(
    summary: dict[str, Any], result_columns: list[str]
) -> dict[str, Any]:
    return {
        "result_columns": result_columns,
        "pre_entry_provenance_complete_count": summary["pre_entry_provenance_complete_count"],
        "pre_entry_provenance_incomplete_count": summary["pre_entry_provenance_incomplete_count"],
        "pre_entry_provenance_status_counts": dict(summary["pre_entry_provenance_status_counts"]),
        "contract_eligibility_mismatch_count": summary["contract_eligibility_mismatch_count"],
        "event_bucket_mismatch_count": summary["event_bucket_mismatch_count"],
        "contract_space_bucket_mismatch_count": summary["contract_space_bucket_mismatch_count"],
        "win_rate_eligibility_mismatch_count": summary["win_rate_eligibility_mismatch_count"],
        "win_rate_guard_exclusion_count": summary["win_rate_guard_exclusion_count"],
        "completed_trade_count": summary["completed_trade_count"],
        "outcome_bucket_counts": dict(summary["outcome_bucket_counts"]),
    }


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if (
        not _is_finite_numeric(args.commission)
        or not _is_finite_numeric(args.spread)
        or not _is_finite_numeric(args.cash)
        or args.commission < 0
        or args.spread < 0
        or args.cash <= 0
    ):
        raise SystemExit(
            "commission/spread must be finite and non-negative; cash must be finite and positive"
        )

    price_path = Path(args.prices).resolve()
    contract_path = Path(args.contracts).resolve()
    engine_source_path = Path(__file__).resolve(strict=True)
    engine_source_snapshot = require_source_snapshot(
        sys.modules.get(__name__),
        globals(),
        engine_source_path,
        "engine source",
    )
    verify_source_snapshot(engine_source_snapshot, "engine source")
    engine_source_sha256 = engine_source_snapshot.sha256

    output_dir = Path(args.output_dir).resolve()
    outputs = [output_dir / name for name in ("results.csv", "summary.json", "run_metadata.json")]
    _check_output_paths([price_path, contract_path, engine_source_path], outputs)
    if output_dir.exists() or output_dir.is_symlink():
        raise FileExistsError(
            f"refusing to reuse output directory: {output_dir}; use a new output directory"
        )

    # Hash exactly the immutable bytes consumed by the loaders before any write.
    price_bytes = price_path.read_bytes()
    contract_bytes = contract_path.read_bytes()
    price_hash = sha256_bytes(price_bytes)
    contract_hash = sha256_bytes(contract_bytes)
    prices = load_prices(BytesIO(price_bytes), default_symbol=args.symbol)
    contracts = load_contracts(BytesIO(contract_bytes))
    results = run_contracts(
        contracts,
        prices,
        commission=args.commission,
        spread=args.spread,
        cash=args.cash,
    )
    summary = build_summary(results)

    verify_source_snapshot(engine_source_snapshot, "engine source")
    _check_output_paths([price_path, contract_path, engine_source_path], outputs)

    results_frame = pd.DataFrame(results)
    results_csv_bytes = results_frame.to_csv(index=False).encode("utf-8")
    results_file_sha256 = sha256_bytes(results_csv_bytes)
    result_set_sha256 = canonical_csv_sha256(results_csv_bytes)
    results_path = output_dir / "results.csv"

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pa-backtest-artifact-", dir=output_dir.parent) as staging_dir:
        staging_root = Path(staging_dir)
        (staging_root / "results.csv").write_bytes(results_csv_bytes)

        summary["result_set_sha256"] = result_set_sha256
        summary["results_file_sha256"] = results_file_sha256
        summary["engine_source_sha256"] = engine_source_sha256
        summary["run_metadata"] = {
            "engine_version": ENGINE_VERSION,
            "backtesting_version": getattr(backtesting, "__version__", "unknown"),
            "python_version": platform.python_version(),
            "pandas_version": pd.__version__,
            "numpy_version": np.__version__,
            "engine_source": str(engine_source_path),
            "engine_source_sha256": engine_source_sha256,
            "data_source": args.data_source,
            "data_status": args.data_status,
            "as_of_time": args.as_of_time,
            "price_file": str(price_path),
            "price_file_sha256": price_hash,
            "contract_file": str(contract_path),
            "contract_file_sha256": contract_hash,
            "result_set_sha256": result_set_sha256,
            "results_file": str(results_path),
            "results_file_sha256": results_file_sha256,
            "result_row_count": len(results),
            "summary_provenance": _build_summary_provenance(
                summary, list(results_frame.columns)
            ),
            "commission": args.commission,
            "spread": args.spread,
            "cash": args.cash,
            "scope": "PA Research only; no scanner; no Execution Agent; no Codex Trading changes",
        }
        summary_text = json.dumps(summary, ensure_ascii=False, indent=2, default=_json_default)
        metadata_text = json.dumps(
            summary["run_metadata"], ensure_ascii=False, indent=2, default=_json_default
        )
        (staging_root / "summary.json").write_text(summary_text + "\n", encoding="utf-8")
        (staging_root / "run_metadata.json").write_text(metadata_text + "\n", encoding="utf-8")
        verify_source_snapshot(engine_source_snapshot, "engine source")
        _publish_directory_no_replace(staging_root, output_dir)

    print(summary_text)
    return 0


__all__ = [
    "BacktestContract",
    "COMPLETED_PATH_RESULTS",
    "ContractValidationError",
    "ENGINE_VERSION",
    "H_L_LABELS",
    "PRICE_COLUMNS",
    "PRICE_COLUMN_ALIASES",
    "REQUIRED_CONTRACT_COLUMNS",
    "SUPPORTED_DIRECTIONS",
    "SUPPORTED_EMA_SLOPES",
    "SUPPORTED_GAP_POLICIES",
    "SUPPORTED_H_L_EMA_GATES",
    "SUPPORTED_LABELS",
    "SUPPORTED_META_CONFLUENCE",
    "SUPPORTED_ORDER_BRANCHES",
    "SUPPORTED_PATTERNS",
    "SUPPORTED_SPACE_STATUSES",
    "THIRD_PUSH_LABELS",
    "TRADE_RESULTS",
    "build_summary",
    "load_contracts",
    "load_prices",
    "main",
    "run_contract",
    "run_contracts",
    "validate_contract",
]


if __name__ == "__main__":
    raise SystemExit(main())
