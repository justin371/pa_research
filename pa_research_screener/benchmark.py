"""P2 Rolling Blind Replay Benchmark & Calibration Engine.

Evaluates pattern detectors, Weekly+Daily MTF alignment, and pre-entry gates strictly
causally across historical trading dates:
1. At each rolling cutoff date `T`, Stage 1/2/3 receive ONLY truncated bars `<= T`
   (zero future lookahead).
2. Actionable candidates are frozen into `AiReplayContract`s with honest provenance
   (never `human_chart_review`) and cross-date cooldown deduplication.
3. Frozen contracts are replayed via `replay_ai_contracts` (backtesting.py) and
   stratified by pattern, Weekly+Daily MTF alignment, market cycle, confidence bucket,
   and trap/failure diagnostics.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from pa_research_backtest._fs import sha256_bytes
from pa_research_screener.data_loader import slice_as_of
from pa_research_screener.market_context import (
    compute_market_and_sector_regimes,
    enrich_metadata_with_context,
)
from pa_research_screener.models import (
    AiReplayContract,
    QuantSnapshot,
    SCREENER_VERSION,
    SymbolMetadata,
    VisionReview,
)
from pa_research_screener.prefilter import PrefilterConfig, run_prefilter
from pa_research_screener.replay_adapter import (
    _summarize_slice,
    build_ai_replay_summary,
    replay_ai_contracts,
)
from pa_research_screener.selector import (
    SelectionConfig,
    candidates_to_replay_contracts,
    select_candidates,
)
from pa_research_screener.universe import ALL_CONTEXT_ETFS
from pa_research_screener.vision_protocol import (
    build_vision_packet,
    run_heuristic_baseline_reviewer,
)


ReviewerFn = Callable[[Mapping[str, Any]], list[VisionReview]]


@dataclass(frozen=True)
class BenchmarkConfig:
    """Configuration for rolling blind historical replay calibration."""

    step_bars: int = 5
    min_history_bars: int = 80
    min_future_bars: int = 16
    start_date: str | None = None
    end_date: str | None = None
    max_dates: int | None = None
    max_phase: int = 2
    enabled_patterns: tuple[str, ...] | None = None
    min_avg_20d_dollar_volume_usd: float = 50_000_000.0
    top_k_per_date: int = 5
    min_space_r: float = 1.0
    min_confidence: float = 0.45
    enforce_hl_ema_gate: bool = True
    block_counter_weekly_mtf: bool = True
    block_counter_market_regime: bool = True
    require_two_year_for_actionable: bool = False
    default_rr_target: float = 2.0
    max_hold_bars: int = 15
    gap_policy: str = "skip"
    min_signal_body_ratio: float = 0.0
    min_signal_close_strength: float = 0.0
    max_ema20_extension_atr: float | None = None
    require_strong_a_leg: bool = False
    cooldown_bars: int = 10
    mtf_filter: str | None = None  # e.g. "aligned" to keep only Weekly-aligned setups
    commission: float = 0.0
    spread: float = 0.0
    cash: float = 1_000_000.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _confidence_bucket(confidence: float) -> str:
    if confidence >= 0.75:
        return "0.75-1.00"
    if confidence >= 0.60:
        return "0.60-0.75"
    if confidence >= 0.45:
        return "0.45-0.60"
    return "<0.45"


def select_rolling_cutoff_dates(
    universe: Mapping[str, pd.DataFrame],
    config: BenchmarkConfig,
) -> list[pd.Timestamp]:
    """Select sorted causal cutoff dates with enough pre-history and post-horizon bars."""
    all_dates: set[pd.Timestamp] = set()
    for df in universe.values():
        if df is not None and not df.empty:
            all_dates.update(pd.Timestamp(dt).normalize() for dt in df.index)
    ordered = sorted(all_dates)
    if len(ordered) <= config.min_history_bars + config.min_future_bars:
        return []

    start_idx = max(0, config.min_history_bars - 1)
    end_idx = len(ordered) - max(1, config.min_future_bars)
    candidates = ordered[start_idx:end_idx]

    if config.start_date:
        s_ts = pd.Timestamp(config.start_date).normalize()
        candidates = [d for d in candidates if d >= s_ts]
    if config.end_date:
        e_ts = pd.Timestamp(config.end_date).normalize()
        candidates = [d for d in candidates if d <= e_ts]

    step = max(1, int(config.step_bars))
    sampled = candidates[::step]
    if config.max_dates is not None and config.max_dates > 0:
        sampled = sampled[: config.max_dates]
    return sampled


def run_rolling_blind_benchmark(
    universe: Mapping[str, pd.DataFrame],
    *,
    repo_root: Path,
    metadata_by_symbol: Mapping[str, SymbolMetadata] | None = None,
    config: BenchmarkConfig | None = None,
    reviewer_fn: ReviewerFn | None = None,
) -> dict[str, Any]:
    """Run strictly zero-lookahead rolling blind screening + independent replay calibration."""
    cfg = config or BenchmarkConfig()
    reviewer = reviewer_fn or run_heuristic_baseline_reviewer
    cutoff_dates = select_rolling_cutoff_dates(universe, cfg)
    etf_set = set(ALL_CONTEXT_ETFS)
    base_meta = metadata_by_symbol or {}

    all_contracts: list[AiReplayContract] = []
    contract_context: dict[str, dict[str, Any]] = {}
    seen_lineages: set[str] = set()
    last_trade_date_idx: dict[tuple[str, str, str], int] = {}

    prefilter_cfg = PrefilterConfig(
        min_bars=min(60, cfg.min_history_bars),
        require_two_year_context=False,
        min_avg_20d_dollar_volume_usd=cfg.min_avg_20d_dollar_volume_usd,
        exclude_earnings_3_sessions=True,
        require_pattern_hint=True,
        max_candidates=max(cfg.top_k_per_date * 4, 20),
        enabled_patterns=cfg.enabled_patterns,
        max_phase=cfg.max_phase,
        include_weekly_context=True,
    )
    select_cfg = SelectionConfig(
        top_k=cfg.top_k_per_date,
        min_space_r=cfg.min_space_r,
        min_confidence=cfg.min_confidence,
        enforce_hl_ema_gate=cfg.enforce_hl_ema_gate,
        block_counter_weekly_mtf=cfg.block_counter_weekly_mtf,
        block_counter_market_regime=cfg.block_counter_market_regime,
        require_two_year_for_actionable=cfg.require_two_year_for_actionable,
        default_rr_target=cfg.default_rr_target,
        max_hold_bars=cfg.max_hold_bars,
        default_gap_policy=cfg.gap_policy,
        min_signal_body_ratio=cfg.min_signal_body_ratio,
        min_signal_close_strength=cfg.min_signal_close_strength,
        max_ema20_extension_atr=cfg.max_ema20_extension_atr,
        require_strong_a_leg=cfg.require_strong_a_leg,
    )

    total_evaluated_snapshots = 0
    total_prefilter_passed = 0
    date_index_map = {dt: idx for idx, dt in enumerate(sorted({pd.Timestamp(d).normalize() for df in universe.values() for d in df.index}))}

    for cutoff_ts in cutoff_dates:
        cutoff_str = cutoff_ts.strftime("%Y-%m-%d")
        # STRICT BLIND ISOLATION: slice every symbol <= cutoff_ts before Stage 1/2/3.
        # Cap lookback to 550 bars (>=504 bars for '>=2y' & EMA200/Weekly EMA50) for fast multi-year scans.
        blind_all: dict[str, pd.DataFrame] = {}
        for sym, df in universe.items():
            sliced = slice_as_of(df, cutoff_ts)
            if len(sliced) >= prefilter_cfg.min_bars and pd.Timestamp(sliced.index[-1]).normalize() == cutoff_ts:
                blind_all[sym] = sliced.iloc[-550:] if len(sliced) > 550 else sliced
        if not blind_all:
            continue

        ctx_summary = compute_market_and_sector_regimes(blind_all, cutoff_ts)
        non_etf = {s: df for s, df in blind_all.items() if s not in etf_set}
        scan_universe = non_etf if non_etf else blind_all
        enriched_meta = enrich_metadata_with_context(list(scan_universe.keys()), base_meta, ctx_summary)

        passed, all_snaps = run_prefilter(
            scan_universe,
            cutoff_ts,
            repo_root=repo_root,
            metadata_by_symbol=enriched_meta,
            config=prefilter_cfg,
        )
        total_evaluated_snapshots += len(all_snaps)
        total_prefilter_passed += len(passed)
        if not passed:
            continue

        packet_items: list[tuple[QuantSnapshot, str, str]] = [
            (snap, "", "") for snap in passed
        ]
        packet = build_vision_packet(
            as_of_date=cutoff_str,
            price_source="rolling_blind_benchmark_in_memory",
            items=packet_items,
            config_summary={"cutoff_date": cutoff_str, "max_phase": cfg.max_phase},
        )
        reviews = reviewer(packet)
        snaps_by_sym = {snap.symbol: snap for snap in passed}
        selected, _ = select_candidates(
            scan_universe,
            snaps_by_sym,
            reviews,
            config=select_cfg,
        )

        # Apply optional Weekly+Daily MTF filter and cross-date cooldown / lineage dedup.
        cur_bar_pos = date_index_map.get(cutoff_ts, 0)
        filtered_selected = []
        for cand in selected:
            if cfg.mtf_filter and cand.quant.mtf_alignment != cfg.mtf_filter:
                continue
            lin_key = cand.lineage_id.casefold()
            if lin_key in seen_lineages:
                continue
            cd_key = (cand.symbol, cand.review.primary_pattern, cand.review.direction)
            prev_pos = last_trade_date_idx.get(cd_key)
            if prev_pos is not None and (cur_bar_pos - prev_pos) < cfg.cooldown_bars:
                continue
            seen_lineages.add(lin_key)
            last_trade_date_idx[cd_key] = cur_bar_pos
            filtered_selected.append(cand)

        day_contracts = candidates_to_replay_contracts(
            filtered_selected,
            max_hold_bars=cfg.max_hold_bars,
            gap_policy=cfg.gap_policy,
        )
        cand_by_id = {c.sample_id: c for c in filtered_selected}
        for contract in day_contracts:
            all_contracts.append(contract)
            cand = cand_by_id[contract.sample_id]
            w_ctx = cand.quant.weekly_context or {}
            contract_context[contract.sample_id] = {
                "mtf_alignment": cand.quant.mtf_alignment,
                "weekly_bias": str(w_ctx.get("weekly_bias", "unknown")),
                "weekly_market_cycle": str(w_ctx.get("weekly_market_cycle", "unknown")),
                "sector": cand.quant.metadata.sector,
                "sector_state": cand.quant.metadata.sector_state,
                "market_state": cand.quant.metadata.market_state,
                "a_leg_quality": cand.review.a_leg_quality,
                "b_leg_class": cand.review.b_leg_class,
                "confidence_bucket": _confidence_bucket(contract.confidence),
            }

    # Replay ALL frozen pre-entry contracts cleanly against full historical OHLCV.
    raw_results = replay_ai_contracts(
        all_contracts,
        universe,
        commission=cfg.commission,
        spread=cfg.spread,
        cash=cfg.cash,
    )
    enriched_results: list[dict[str, Any]] = []
    for row in raw_results:
        extra = contract_context.get(row["sample_id"], {})
        merged = {**row, **extra}
        # Trap diagnostics: fast stop-out (<=2 bars) or hit first obstacle then stopped out
        bars_held = merged.get("bars_held")
        is_stop = merged.get("exit_reason") == "stop"
        merged["fast_stop_trap"] = bool(is_stop and bars_held is not None and int(bars_held) <= 2)
        merged["obstacle_reversal_trap"] = bool(is_stop and merged.get("first_obstacle_hit") == "yes")
        enriched_results.append(merged)

    summary = build_calibration_summary(
        enriched_results,
        config=cfg,
        cutoff_dates=[d.strftime("%Y-%m-%d") for d in cutoff_dates],
        universe_symbols=len(universe),
        evaluated_snapshots=total_evaluated_snapshots,
        prefilter_passed=total_prefilter_passed,
    )
    return {
        "contracts": all_contracts,
        "results": enriched_results,
        "summary": summary,
    }


def build_calibration_summary(
    results: Sequence[dict[str, Any]],
    *,
    config: BenchmarkConfig,
    cutoff_dates: Sequence[str],
    universe_symbols: int,
    evaluated_snapshots: int,
    prefilter_passed: int,
) -> dict[str, Any]:
    """Build full stratified calibration dashboard metrics from rolling blind replay rows."""
    base = build_ai_replay_summary(results)

    def _stratify(key: str) -> dict[str, Any]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for row in results:
            label = str(row.get(key) or "unknown")
            buckets.setdefault(label, []).append(row)
        return {k: _summarize_slice(v) for k, v in sorted(buckets.items())}

    comparable = [
        r
        for r in results
        if r.get("fill_status") == "filled"
        and r.get("evidence_status") == "comparable"
        and r.get("realized_R") is not None
    ]
    fast_traps = sum(1 for r in comparable if r.get("fast_stop_trap"))
    obs_traps = sum(1 for r in comparable if r.get("obstacle_reversal_trap"))
    stop_count = sum(1 for r in comparable if r.get("exit_reason") == "stop")
    target_count = sum(1 for r in comparable if r.get("exit_reason") == "target")
    time_exit_count = sum(1 for r in comparable if r.get("exit_reason") == "time_exit")

    leaderboard: list[dict[str, Any]] = []
    for pat, metrics in base["by_primary_pattern"].items():
        n_comp = int(metrics["completed_comparable_count"])
        leaderboard.append(
            {
                "primary_pattern": pat,
                "contracts": int(metrics["contract_count"]),
                "completed_trades": n_comp,
                "win_rate_pct": metrics["win_rate_pct"],
                "avg_realized_R": metrics["avg_realized_R"],
                "total_realized_R": metrics["total_realized_R"],
                "profit_factor": metrics["profit_factor"],
                "first_obstacle_hit_rate_pct": metrics["first_obstacle_hit_rate_pct"],
                "sample_reliability": "adequate_n>=20" if n_comp >= 20 else "low_sample_size_n<20",
            }
        )
    leaderboard.sort(
        key=lambda item: (
            item["completed_trades"] > 0,
            float(item["avg_realized_R"]) if item["avg_realized_R"] is not None else -999.0,
            item["completed_trades"],
        ),
        reverse=True,
    )

    return {
        **base,
        "benchmark_scope": {
            "screener_version": SCREENER_VERSION,
            "universe_symbols": universe_symbols,
            "cutoff_date_count": len(cutoff_dates),
            "first_cutoff_date": cutoff_dates[0] if cutoff_dates else None,
            "last_cutoff_date": cutoff_dates[-1] if cutoff_dates else None,
            "evaluated_snapshots": evaluated_snapshots,
            "prefilter_passed": prefilter_passed,
            "config": config.to_dict(),
        },
        "by_mtf_alignment": _stratify("mtf_alignment"),
        "by_weekly_bias": _stratify("weekly_bias"),
        "by_confidence_bucket": _stratify("confidence_bucket"),
        "by_market_state": _stratify("market_state"),
        "trap_diagnostics": {
            "completed_comparable_count": len(comparable),
            "target_exits": target_count,
            "stop_exits": stop_count,
            "time_exits": time_exit_count,
            "fast_stop_traps_le_2_bars": fast_traps,
            "fast_stop_trap_rate_pct": round(fast_traps / len(comparable) * 100.0, 2) if comparable else None,
            "obstacle_hit_then_stopped": obs_traps,
            "obstacle_reversal_trap_rate_pct": round(obs_traps / len(comparable) * 100.0, 2) if comparable else None,
        },
        "pattern_leaderboard": leaderboard,
    }


def render_benchmark_markdown(summary: Mapping[str, Any]) -> str:
    """Render a concise Markdown calibration report from a benchmark summary dict."""
    scope = summary.get("benchmark_scope") or {}
    overall = summary.get("overall") or {}
    traps = summary.get("trap_diagnostics") or {}

    def _fmt(val: Any, suffix: str = "") -> str:
        return "n/a" if val is None else f"{val}{suffix}"

    lines = [
        "# PA Research Rolling Blind Replay Calibration Report",
        "",
        f"- **Provenance**: `{summary.get('provenance_scope', 'research_only')}`",
        f"- **Universe / Cutoffs**: {scope.get('universe_symbols', 0)} symbols, "
        f"{scope.get('cutoff_date_count', 0)} rolling cutoffs "
        f"(`{scope.get('first_cutoff_date')}` -> `{scope.get('last_cutoff_date')}`)",
        f"- **Pre-entry Contracts**: {overall.get('contract_count', 0)} "
        f"(Filled: {overall.get('filled_count', 0)}, Completed Comparable: {overall.get('completed_comparable_count', 0)}, "
        f"No-Fill: {overall.get('no_fill_count', 0)}, Gap-Skip: {overall.get('opening_skip_count', 0)}, "
        f"Ambiguous Excluded: {overall.get('ambiguous_excluded_count', 0)})",
        f"- **Overall Completed Stats**: Win Rate = **{_fmt(overall.get('win_rate_pct'), '%')}**, "
        f"Avg R = **{_fmt(overall.get('avg_realized_R'), 'R')}**, "
        f"Total R = **{_fmt(overall.get('total_realized_R'), 'R')}**, "
        f"PF = **{_fmt(overall.get('profit_factor'))}**, "
        f"Max DD = **{_fmt(overall.get('max_drawdown_R'), 'R')}**, "
        f"1st Obstacle Hit = **{_fmt(overall.get('first_obstacle_hit_rate_pct'), '%')}**",
        "",
        "## 1. Pattern Leaderboard (Stratified by Primary Pattern)",
        "",
        "| Pattern | Contracts | Completed | Win Rate | Avg R | Total R | PF | 1st Obstacle Hit | Sample Reliability |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for row in summary.get("pattern_leaderboard") or []:
        lines.append(
            f"| `{row['primary_pattern']}` | {row['contracts']} | {row['completed_trades']} | "
            f"{_fmt(row['win_rate_pct'], '%')} | {_fmt(row['avg_realized_R'], 'R')} | "
            f"{_fmt(row['total_realized_R'], 'R')} | {_fmt(row['profit_factor'])} | "
            f"{_fmt(row['first_obstacle_hit_rate_pct'], '%')} | `{row['sample_reliability']}` |"
        )

    lines.extend(
        [
            "",
            "## 2. Weekly + Daily Multi-Timeframe Alignment Calibration",
            "",
            "| MTF Alignment | Contracts | Completed | Win Rate | Avg R | Total R | PF |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for key, m in (summary.get("by_mtf_alignment") or {}).items():
        lines.append(
            f"| `{key}` | {m['contract_count']} | {m['completed_comparable_count']} | "
            f"{_fmt(m['win_rate_pct'], '%')} | {_fmt(m['avg_realized_R'], 'R')} | "
            f"{_fmt(m['total_realized_R'], 'R')} | {_fmt(m['profit_factor'])} |"
        )

    lines.extend(
        [
            "",
            "## 3. Confidence Bucket Calibration",
            "",
            "| Confidence Bucket | Contracts | Completed | Win Rate | Avg R | PF |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for key, m in (summary.get("by_confidence_bucket") or {}).items():
        lines.append(
            f"| `{key}` | {m['contract_count']} | {m['completed_comparable_count']} | "
            f"{_fmt(m['win_rate_pct'], '%')} | {_fmt(m['avg_realized_R'], 'R')} | "
            f"{_fmt(m['profit_factor'])} |"
        )

    lines.extend(
        [
            "",
            "## 4. Trap & Exit Diagnostics",
            "",
            f"- Target exits: **{traps.get('target_exits', 0)}** | Stop exits: **{traps.get('stop_exits', 0)}** | Time exits: **{traps.get('time_exits', 0)}**",
            f"- Fast stop-out traps (`<= 2` bars): **{traps.get('fast_stop_traps_le_2_bars', 0)}** ({_fmt(traps.get('fast_stop_trap_rate_pct'), '%')})",
            f"- Hit 1st obstacle then stopped out: **{traps.get('obstacle_hit_then_stopped', 0)}** ({_fmt(traps.get('obstacle_reversal_trap_rate_pct'), '%')})",
            "",
            "> Research-only descriptive calibration (`algorithmic_heuristic_v1` / AI replay). "
            "Small sample buckets (`n < 20`) are not statistically conclusive and do not authorize production trading.",
        ]
    )
    return "\n".join(lines) + "\n"


def export_benchmark_bundle(
    benchmark_output: Mapping[str, Any],
    output_dir: str | Path,
) -> dict[str, str]:
    """Write benchmark_contracts.csv, benchmark_results.csv, benchmark_summary.json, benchmark_report.md."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    contracts: Sequence[AiReplayContract] = benchmark_output.get("contracts") or []
    results: Sequence[dict[str, Any]] = benchmark_output.get("results") or []
    summary: dict[str, Any] = dict(benchmark_output.get("summary") or {})

    contracts_path = out_root / "benchmark_contracts.csv"
    results_path = out_root / "benchmark_results.csv"
    summary_path = out_root / "benchmark_summary.json"
    report_path = out_root / "benchmark_report.md"

    c_df = pd.DataFrame([c.to_dict() for c in contracts])
    c_df.to_csv(contracts_path, index=False)

    r_df = pd.DataFrame(list(results))
    r_bytes = r_df.to_csv(index=False).encode("utf-8")
    results_path.write_bytes(r_bytes)

    summary["results_file_sha256"] = sha256_bytes(r_bytes)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report_path.write_text(render_benchmark_markdown(summary), encoding="utf-8")

    return {
        "contracts_csv": str(contracts_path),
        "results_csv": str(results_path),
        "summary_json": str(summary_path),
        "report_md": str(report_path),
    }
