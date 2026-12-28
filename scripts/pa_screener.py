#!/usr/bin/env python3
"""CLI for the hybrid Al Brooks Price Action pattern recognizer and stock screener.

Subcommands:
  prepare  Stage 1 causal pre-filter + outcome-hidden Daily chart rendering + vision_packet.json
  review   Stage 2 validate Agent/external reviews OR run heuristic / --vision-cmd reviewer
  select   Stage 3 exact OHLC snapping, hard gates, Top-K ranking, reports, and annotated PNGs
  replay   Stage 4 independent AI/automated historical replay and stratified evaluation
  run      End-to-end one-shot pipeline (prepare -> review -> select [-> replay])
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pa_research_screener.chart_renderer import render_review_chart  # noqa: E402
from pa_research_screener.data_loader import (  # noqa: E402
    load_metadata_csv,
    load_ohlcv_universe,
    resolve_as_of_date,
    slice_as_of,
)
from pa_research_screener.models import QuantSnapshot  # noqa: E402
from pa_research_screener.prefilter import PrefilterConfig, run_prefilter  # noqa: E402
from pa_research_screener.replay_adapter import (  # noqa: E402
    build_ai_replay_summary,
    export_ai_replay_artifacts,
    load_ai_replay_contracts,
    replay_ai_contracts,
)
from pa_research_screener.reporter import export_selection_bundle  # noqa: E402
from pa_research_screener.selector import SelectionConfig, select_candidates  # noqa: E402
from pa_research_screener.vision_protocol import (  # noqa: E402
    build_vision_packet,
    load_vision_reviews,
    run_external_vision_command,
    run_heuristic_baseline_reviewer,
    save_vision_reviews,
    validate_vision_review,
)
from pa_research_screener.web_pipeline import (  # noqa: E402
    WebSelectionConfig,
    build_web_capture_plan,
    export_web_selection_bundle,
    load_web_reviews,
    select_web_candidates,
    validate_web_review,
)
from pa_research_screener.market_fetch import (  # noqa: E402
    MarketFetchNetworkError,
    fetch_universe_daily_ohlcv,
    save_fetched_universe_csv,
)
from pa_research_screener.universe import load_universe_symbols  # noqa: E402


def _parse_csv_list(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or None


def _run_prepare(args: argparse.Namespace) -> Path:
    symbols = _parse_csv_list(args.symbols)
    patterns = _parse_csv_list(args.patterns)
    universe = load_ohlcv_universe(args.prices, symbols=symbols)
    as_of_ts = resolve_as_of_date(universe, args.as_of_date)
    as_of_str = as_of_ts.strftime("%Y-%m-%d")
    metadata = load_metadata_csv(args.metadata, as_of_date=as_of_ts)

    cfg = PrefilterConfig(
        min_bars=args.min_bars,
        require_two_year_context=args.strict_2y,
        min_avg_20d_dollar_volume_usd=args.min_dollar_volume,
        enforce_market_cap=args.enforce_market_cap,
        exclude_earnings_3_sessions=not args.allow_earnings,
        require_pattern_hint=args.require_hint,
        max_candidates=args.max_candidates,
        enabled_patterns=tuple(p.upper() for p in patterns) if patterns else None,
    )
    passed, all_snaps = run_prefilter(
        universe,
        as_of_ts,
        repo_root=REPO_ROOT,
        metadata_by_symbol=metadata,
        config=cfg,
    )

    out_dir = Path(args.output_dir).resolve()
    charts_dir = out_dir / "review_charts"
    out_dir.mkdir(parents=True, exist_ok=True)

    packet_items: list[tuple[QuantSnapshot, str, str]] = []
    for snap in passed:
        chart_path = charts_dir / f"{snap.symbol}_{snap.as_of_date}.png"
        sha = render_review_chart(
            snap.symbol,
            universe[snap.symbol],
            as_of_ts,
            chart_path,
            daily_window=args.daily_window,
            local_window=args.local_window,
            identity_hidden=args.identity_hidden,
        )
        rel_chart = str(chart_path.relative_to(out_dir)).replace("\\", "/")
        packet_items.append((snap, rel_chart, sha))

    packet = build_vision_packet(
        as_of_date=as_of_str,
        price_source=str(Path(args.prices).resolve()),
        items=packet_items,
        config_summary={
            "universe_symbols": len(universe),
            "analyzed_symbols": len(all_snaps),
            "passed_prefilter": len(passed),
            "min_avg_20d_dollar_volume_usd": cfg.min_avg_20d_dollar_volume_usd,
            "require_two_year_context": cfg.require_two_year_context,
            "require_pattern_hint": cfg.require_pattern_hint,
        },
    )
    packet_path = out_dir / "vision_packet.json"
    packet_path.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "stage": "prepare",
                "as_of_date": as_of_str,
                "universe_count": len(universe),
                "prefilter_passed": len(passed),
                "vision_packet": str(packet_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return packet_path


def _validate_reviews_against_packet(
    packet: dict,
    reviews: list,
    universe: dict | None = None,
) -> None:
    expected_sha = {
        str(item["symbol"]).upper(): str(item.get("chart_sha256", "")).lower()
        for item in packet.get("items", [])
    }
    all_errors: list[str] = []
    for rev in reviews:
        bars = None
        if universe and rev.symbol in universe:
            bars = slice_as_of(universe[rev.symbol], rev.as_of_date)
        errs = validate_vision_review(
            rev,
            expected_chart_sha256=expected_sha.get(rev.symbol),
            symbol_bars=bars,
        )
        for err in errs:
            all_errors.append(f"{rev.symbol}: {err}")
    if all_errors:
        raise SystemExit("Vision review validation failed:\n  - " + "\n  - ".join(all_errors))


def _run_review(args: argparse.Namespace) -> Path:
    packet_path = Path(args.packet).resolve()
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    out_path = Path(args.output).resolve() if args.output else packet_path.parent / "vision_reviews.json"

    universe = None
    if getattr(args, "prices", None):
        universe = load_ohlcv_universe(args.prices)
    elif packet.get("price_source") and Path(packet["price_source"]).exists():
        universe = load_ohlcv_universe(packet["price_source"])

    if args.validate_only:
        reviews = load_vision_reviews(out_path)
        _validate_reviews_against_packet(packet, reviews, universe)
        print(
            json.dumps(
                {
                    "stage": "review_validate",
                    "status": "ok",
                    "review_count": len(reviews),
                    "reviews_path": str(out_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return out_path

    if args.reviewer == "heuristic":
        reviews = run_heuristic_baseline_reviewer(packet)
        save_vision_reviews(out_path, reviews)
    elif args.reviewer == "external":
        if not args.vision_cmd:
            raise SystemExit("--vision-cmd is required when --reviewer external")
        reviews = run_external_vision_command(
            args.vision_cmd,
            packet_path=packet_path,
            output_path=out_path,
            timeout_sec=args.timeout_sec,
        )
    else:
        raise SystemExit(f"Unsupported reviewer mode: {args.reviewer}")

    _validate_reviews_against_packet(packet, reviews, universe)
    print(
        json.dumps(
            {
                "stage": "review",
                "reviewer": args.reviewer,
                "review_count": len(reviews),
                "reviews_path": str(out_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return out_path


def _run_select(args: argparse.Namespace) -> dict:
    packet_path = Path(args.packet).resolve()
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    price_source = args.prices or packet.get("price_source")
    if not price_source:
        raise SystemExit("--prices is required when packet has no price_source")
    universe = load_ohlcv_universe(price_source)
    reviews = load_vision_reviews(args.reviews)
    _validate_reviews_against_packet(packet, reviews, universe)

    snaps_by_symbol: dict[str, QuantSnapshot] = {}
    chart_paths: dict[str, str] = {}
    for item in packet.get("items", []):
        snap = QuantSnapshot.from_dict(item["quant_snapshot"])
        snaps_by_symbol[snap.symbol] = snap
        chart_paths[snap.symbol] = str(item.get("chart_path", ""))

    cfg = SelectionConfig(
        top_k=args.top_k,
        min_space_r=args.min_space_r,
        min_confidence=args.min_confidence,
        enforce_hl_ema_gate=not args.no_hl_ema_gate,
        require_two_year_for_actionable=args.strict_2y,
        default_rr_target=args.rr_target,
        max_hold_bars=args.max_hold_bars,
        default_gap_policy=args.gap_policy,
    )
    selected, all_evaluated = select_candidates(
        universe,
        snaps_by_symbol,
        reviews,
        review_chart_paths=chart_paths,
        config=cfg,
    )
    out_dir = Path(args.output_dir).resolve() if args.output_dir else packet_path.parent
    bundle = export_selection_bundle(
        as_of_date=str(packet["as_of_date"]),
        universe=universe,
        selected=selected,
        all_evaluated=all_evaluated,
        output_dir=out_dir,
        render_charts=not args.no_charts,
        max_hold_bars=cfg.max_hold_bars,
        gap_policy=cfg.default_gap_policy,
    )
    print(json.dumps({"stage": "select", **bundle}, ensure_ascii=False, indent=2))
    return bundle


def _run_replay(args: argparse.Namespace) -> dict:
    universe = load_ohlcv_universe(args.prices)
    contracts = load_ai_replay_contracts(args.contracts)
    results = replay_ai_contracts(
        contracts,
        universe,
        commission=args.commission,
        spread=args.spread,
        cash=args.cash,
    )
    summary = build_ai_replay_summary(results)
    artifacts = export_ai_replay_artifacts(results, summary, args.output_dir)
    print(
        json.dumps(
            {
                "stage": "replay",
                "artifacts": artifacts,
                "overall": summary["overall"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return {"artifacts": artifacts, "summary": summary}


def _run_web_init(args: argparse.Namespace) -> Path:
    symbols = _parse_csv_list(args.symbols) or []
    plan = build_web_capture_plan(
        symbols=symbols,
        site=args.site,
        as_of_date=args.as_of_date or "",
        screener_criteria=args.screener_criteria or "",
    )
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "web_capture_plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "stage": "web_init",
                "source_site": plan["source_site"],
                "target_count": plan["target_count"],
                "plan_path": str(plan_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return plan_path


def _run_web_select(args: argparse.Namespace) -> dict:
    reviews = load_web_reviews(args.reviews)
    all_errors: list[str] = []
    for rev in reviews:
        for err in validate_web_review(rev, require_screenshot_path=not args.allow_missing_screenshots):
            all_errors.append(f"{rev.symbol}: {err}")
    if all_errors:
        raise SystemExit("Web review validation failed:\n  - " + "\n  - ".join(all_errors))

    cfg = WebSelectionConfig(
        top_k=args.top_k,
        min_space_r=args.min_space_r,
        min_confidence=args.min_confidence,
        min_avg_20d_dollar_volume_usd=args.min_dollar_volume,
        enforce_hl_ema_gate=not args.no_hl_ema_gate,
        require_two_year_for_actionable=args.strict_2y,
        default_rr_target=args.rr_target,
    )
    selected, all_evaluated = select_web_candidates(reviews, repo_root=REPO_ROOT, config=cfg)
    as_of = args.as_of_date or (reviews[0].as_of_date if reviews else "unknown")
    out_dir = Path(args.output_dir).resolve() if args.output_dir else Path(args.reviews).resolve().parent
    bundle = export_web_selection_bundle(
        as_of_date=as_of,
        selected=selected,
        all_evaluated=all_evaluated,
        output_dir=out_dir,
    )
    print(json.dumps({"stage": "web_select", **bundle}, ensure_ascii=False, indent=2))
    return bundle


def _run_fetch_scan(args: argparse.Namespace) -> dict:
    """Stage 1 online read-only OHLCV fetch + patterns_registry pre-scan -> TradingView shortlist."""
    symbols = load_universe_symbols(
        symbols=_parse_csv_list(args.symbols),
        universe_file=args.universe_file,
    )
    patterns = _parse_csv_list(args.patterns)
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        fetched = fetch_universe_daily_ohlcv(
            symbols,
            source=args.source,
            lookback_range=args.lookback_range,
            max_workers=args.workers,
            timeout_sec=args.timeout_sec,
        )
    except MarketFetchNetworkError as exc:
        fallback_plan = build_web_capture_plan(
            symbols=symbols[: args.max_candidates],
            site=args.site,
            as_of_date=args.as_of_date or "",
            screener_criteria="Fallback to TradingView Screener (terminal outbound network unreachable)",
        )
        plan_path = out_dir / "web_capture_plan.json"
        plan_path.write_text(json.dumps(fallback_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "stage": "fetch_scan",
                    "status": "network_unreachable_fallback_ready",
                    "error": str(exc),
                    "fallback_plan": str(plan_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        raise SystemExit(2)

    if not fetched.universe:
        raise SystemExit("fetch-scan retrieved zero valid symbols")

    as_of_ts = resolve_as_of_date(fetched.universe, args.as_of_date)
    as_of_str = as_of_ts.strftime("%Y-%m-%d")
    cached_csv = save_fetched_universe_csv(fetched.universe, out_dir / "fetched_ohlcv_snapshot.csv")
    metadata = load_metadata_csv(args.metadata, as_of_date=as_of_ts)

    cfg = PrefilterConfig(
        min_bars=args.min_bars,
        require_two_year_context=args.strict_2y,
        min_avg_20d_dollar_volume_usd=args.min_dollar_volume,
        exclude_earnings_3_sessions=not args.allow_earnings,
        require_pattern_hint=not args.include_no_hint,
        max_candidates=args.max_candidates,
        enabled_patterns=tuple(p.upper() for p in patterns) if patterns else None,
    )
    passed, all_snaps = run_prefilter(
        fetched.universe,
        as_of_ts,
        repo_root=REPO_ROOT,
        metadata_by_symbol=metadata,
        config=cfg,
    )

    charts_dir = out_dir / "review_charts"
    packet_items: list[tuple[QuantSnapshot, str, str]] = []
    for snap in passed:
        if not args.no_charts:
            chart_path = charts_dir / f"{snap.symbol}_{snap.as_of_date}.png"
            sha = render_review_chart(
                snap.symbol,
                fetched.universe[snap.symbol],
                as_of_ts,
                chart_path,
                daily_window=args.daily_window,
                local_window=args.local_window,
            )
            rel_chart = str(chart_path.relative_to(out_dir)).replace("\\", "/")
        else:
            rel_chart, sha = "", ""
        packet_items.append((snap, rel_chart, sha))

    packet = build_vision_packet(
        as_of_date=as_of_str,
        price_source=str(cached_csv),
        items=packet_items,
        config_summary={
            "fetched_at": fetched.fetched_at,
            "requested_symbols": len(symbols),
            "fetched_symbols": len(fetched.succeeded),
            "failed_symbols": len(fetched.failed),
            "passed_shortlist": len(passed),
            "min_avg_20d_dollar_volume_usd": cfg.min_avg_20d_dollar_volume_usd,
        },
    )
    packet_path = out_dir / "vision_packet.json"
    packet_path.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Also emit a TradingView browser capture plan pre-populated with the exact shortlisted symbols + hints.
    shortlist_symbols = [snap.symbol for snap in passed]
    web_plan = build_web_capture_plan(
        symbols=shortlist_symbols,
        site=args.site,
        as_of_date=as_of_str,
        screener_criteria=f"Stage 1 patterns_registry shortlist ({len(shortlist_symbols)} of {len(fetched.succeeded)} fetched)",
    )
    hint_map = {
        snap.symbol: [
            {
                "pattern": h.pattern,
                "internal_label": h.internal_label,
                "direction": h.direction,
                "score": h.score,
                "rationale": h.rationale,
            }
            for h in snap.pattern_hints[:3]
        ]
        for snap in passed
    }
    for target in web_plan["targets"]:
        target["stage1_hints"] = hint_map.get(target["symbol"], [])
    plan_path = out_dir / "web_capture_plan.json"
    plan_path.write_text(json.dumps(web_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "stage": "fetch_scan",
        "as_of_date": as_of_str,
        "requested_symbols": len(symbols),
        "fetched_symbols": len(fetched.succeeded),
        "failed_symbols": len(fetched.failed),
        "analyzed_symbols": len(all_snaps),
        "shortlisted_for_tradingview": len(passed),
        "shortlist_symbols": shortlist_symbols,
        "web_capture_plan": str(plan_path),
        "vision_packet": str(packet_path),
        "cached_ohlcv_csv": str(cached_csv),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Hybrid Al Brooks Price Action pattern recognizer, stock screener, and AI replay CLI."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # --- prepare ---
    p_prep = sub.add_parser("prepare", help="Stage 1: causal pre-filter + review charts + vision_packet.json")
    p_prep.add_argument("--prices", required=True, help="Local OHLCV CSV, Parquet, or directory")
    p_prep.add_argument("--output-dir", required=True, help="Output directory for packet & review charts")
    p_prep.add_argument("--as-of-date", default=None, help="Cutoff YYYY-MM-DD (defaults to latest date)")
    p_prep.add_argument("--metadata", default=None, help="Optional symbol metadata CSV (market cap/earnings)")
    p_prep.add_argument("--symbols", default=None, help="Comma-separated symbol subset")
    p_prep.add_argument("--patterns", default=None, help="Comma-separated enabled pattern codes")
    p_prep.add_argument("--min-bars", type=int, default=60)
    p_prep.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_prep.add_argument("--strict-2y", action="store_true", help="Fail prefilter if <504 Daily bars")
    p_prep.add_argument("--enforce-market-cap", action="store_true")
    p_prep.add_argument("--allow-earnings", action="store_true", help="Do not exclude earnings within 3 sessions")
    p_prep.add_argument("--require-hint", action="store_true", help="Keep only symbols with >=1 coarse pattern hint")
    p_prep.add_argument("--max-candidates", type=int, default=25)
    p_prep.add_argument("--daily-window", type=int, default=504)
    p_prep.add_argument("--local-window", type=int, default=120)
    p_prep.add_argument("--identity-hidden", action="store_true")

    # --- review ---
    p_rev = sub.add_parser("review", help="Stage 2: run heuristic/external reviewer or validate AI reviews")
    p_rev.add_argument("--packet", required=True, help="Path to vision_packet.json")
    p_rev.add_argument("--output", default=None, help="Path to vision_reviews.json")
    p_rev.add_argument("--prices", default=None, help="Optional OHLCV path for range sanity check")
    p_rev.add_argument("--reviewer", choices=["heuristic", "external"], default="heuristic")
    p_rev.add_argument("--vision-cmd", default=None, help="External command template with {packet} and {output}")
    p_rev.add_argument("--timeout-sec", type=int, default=300)
    p_rev.add_argument("--validate-only", action="store_true", help="Validate an existing vision_reviews.json")

    # --- select ---
    p_sel = sub.add_parser("select", help="Stage 3: OHLC snap + hard gates + Top-K report & annotated charts")
    p_sel.add_argument("--packet", required=True, help="Path to vision_packet.json")
    p_sel.add_argument("--reviews", required=True, help="Path to vision_reviews.json")
    p_sel.add_argument("--prices", default=None, help="OHLCV path (defaults to packet price_source)")
    p_sel.add_argument("--output-dir", default=None, help="Output directory (defaults to packet dir)")
    p_sel.add_argument("--top-k", type=int, default=5)
    p_sel.add_argument("--min-space-r", type=float, default=1.0)
    p_sel.add_argument("--min-confidence", type=float, default=0.45)
    p_sel.add_argument("--no-hl-ema-gate", action="store_true")
    p_sel.add_argument("--strict-2y", action="store_true")
    p_sel.add_argument("--rr-target", type=float, default=2.0)
    p_sel.add_argument("--max-hold-bars", type=int, default=15)
    p_sel.add_argument("--gap-policy", choices=["skip", "accept_open", "flag_only"], default="skip")
    p_sel.add_argument("--no-charts", action="store_true", help="Skip rendering annotated PNG charts")

    # --- replay ---
    p_rep = sub.add_parser("replay", help="Stage 4: independent AI/automated historical replay evaluation")
    p_rep.add_argument("--prices", required=True, help="Full historical OHLCV CSV/Parquet/dir")
    p_rep.add_argument("--contracts", required=True, help="Path to ai_replay_contracts.csv")
    p_rep.add_argument("--output-dir", required=True, help="Directory for ai_replay_results.csv & summary.json")
    p_rep.add_argument("--commission", type=float, default=0.0)
    p_rep.add_argument("--spread", type=float, default=0.0)
    p_rep.add_argument("--cash", type=float, default=1_000_000.0)

    # --- run (end-to-end) ---
    p_run = sub.add_parser("run", help="One-shot pipeline: prepare -> review -> select [-> replay]")
    p_run.add_argument("--prices", required=True)
    p_run.add_argument("--output-dir", required=True)
    p_run.add_argument("--as-of-date", default=None)
    p_run.add_argument("--metadata", default=None)
    p_run.add_argument("--symbols", default=None)
    p_run.add_argument("--patterns", default=None)
    p_run.add_argument("--min-bars", type=int, default=60)
    p_run.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_run.add_argument("--strict-2y", action="store_true")
    p_run.add_argument("--enforce-market-cap", action="store_true")
    p_run.add_argument("--allow-earnings", action="store_true")
    p_run.add_argument("--require-hint", action="store_true")
    p_run.add_argument("--max-candidates", type=int, default=25)
    p_run.add_argument("--daily-window", type=int, default=504)
    p_run.add_argument("--local-window", type=int, default=120)
    p_run.add_argument("--identity-hidden", action="store_true")
    p_run.add_argument("--reviewer", choices=["heuristic", "external"], default="heuristic")
    p_run.add_argument("--vision-cmd", default=None)
    p_run.add_argument("--timeout-sec", type=int, default=300)
    p_run.add_argument("--top-k", type=int, default=5)
    p_run.add_argument("--min-space-r", type=float, default=1.0)
    p_run.add_argument("--min-confidence", type=float, default=0.45)
    p_run.add_argument("--no-hl-ema-gate", action="store_true")
    p_run.add_argument("--rr-target", type=float, default=2.0)
    p_run.add_argument("--max-hold-bars", type=int, default=15)
    p_run.add_argument("--gap-policy", choices=["skip", "accept_open", "flag_only"], default="skip")
    p_run.add_argument("--no-charts", action="store_true")
    p_run.add_argument("--with-replay", action="store_true", help="Also run Stage 4 historical replay on selected contracts")
    p_run.add_argument("--commission", type=float, default=0.0)
    p_run.add_argument("--spread", type=float, default=0.0)
    p_run.add_argument("--cash", type=float, default=1_000_000.0)

    # --- web-init (CSV-free online capture plan) ---
    p_wi = sub.add_parser("web-init", help="CSV-free: build online chart capture plan (TradingView/Finviz/etc.)")
    p_wi.add_argument("--output-dir", required=True)
    p_wi.add_argument("--symbols", default=None, help="Optional comma-separated tickers (omit if discovering from web screener)")
    p_wi.add_argument("--site", choices=["tradingview", "finviz", "stockcharts", "yahoo"], default="tradingview")
    p_wi.add_argument("--as-of-date", default=None)
    p_wi.add_argument("--screener-criteria", default=None)

    # --- web-select (CSV-free online review validation, ranking & report) ---
    p_ws = sub.add_parser("web-select", help="CSV-free: validate web_reviews.json, apply Brooks gates, and export report")
    p_ws.add_argument("--reviews", required=True, help="Path to web_reviews.json produced from online chart inspection")
    p_ws.add_argument("--output-dir", default=None)
    p_ws.add_argument("--as-of-date", default=None)
    p_ws.add_argument("--top-k", type=int, default=5)
    p_ws.add_argument("--min-space-r", type=float, default=1.0)
    p_ws.add_argument("--min-confidence", type=float, default=0.45)
    p_ws.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_ws.add_argument("--no-hl-ema-gate", action="store_true")
    p_ws.add_argument("--strict-2y", action="store_true")
    p_ws.add_argument("--rr-target", type=float, default=2.0)
    p_ws.add_argument("--allow-missing-screenshots", action="store_true")

    # --- fetch-scan (read-only online OHLCV universe pre-scan -> TradingView shortlist) ---
    p_fs = sub.add_parser(
        "fetch-scan",
        help="Read-only online OHLCV fetch + patterns_registry Stage 1 scan -> TradingView shortlist",
    )
    p_fs.add_argument("--output-dir", required=True)
    p_fs.add_argument("--as-of-date", default=None, help="Completed Daily bar cutoff YYYY-MM-DD")
    p_fs.add_argument("--symbols", default=None, help="Optional comma-separated tickers (defaults to US liquid universe)")
    p_fs.add_argument("--universe-file", default=None, help="Optional text/CSV ticker list")
    p_fs.add_argument("--metadata", default=None, help="Optional earnings/market-cap metadata CSV")
    p_fs.add_argument("--patterns", default=None, help="Comma-separated enabled pattern codes")
    p_fs.add_argument("--source", choices=["auto", "yahoo", "stooq"], default="auto")
    p_fs.add_argument("--site", choices=["tradingview", "finviz", "stockcharts", "yahoo"], default="tradingview")
    p_fs.add_argument("--lookback-range", default="3y")
    p_fs.add_argument("--workers", type=int, default=8)
    p_fs.add_argument("--timeout-sec", type=float, default=12.0)
    p_fs.add_argument("--min-bars", type=int, default=60)
    p_fs.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_fs.add_argument("--strict-2y", action="store_true")
    p_fs.add_argument("--allow-earnings", action="store_true")
    p_fs.add_argument("--include-no-hint", action="store_true")
    p_fs.add_argument("--max-candidates", type=int, default=15)
    p_fs.add_argument("--daily-window", type=int, default=504)
    p_fs.add_argument("--local-window", type=int, default=120)
    p_fs.add_argument("--no-charts", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "prepare":
        _run_prepare(args)
        return 0
    if args.command == "review":
        _run_review(args)
        return 0
    if args.command == "select":
        _run_select(args)
        return 0
    if args.command == "replay":
        _run_replay(args)
        return 0
    if args.command == "web-init":
        _run_web_init(args)
        return 0
    if args.command == "web-select":
        _run_web_select(args)
        return 0
    if args.command == "fetch-scan":
        _run_fetch_scan(args)
        return 0
    if args.command == "run":
        packet_path = _run_prepare(args)
        args.packet = str(packet_path)
        args.output = str(packet_path.parent / "vision_reviews.json")
        args.validate_only = False
        reviews_path = _run_review(args)
        args.reviews = str(reviews_path)
        bundle = _run_select(args)
        if args.with_replay:
            args.contracts = bundle["ai_replay_contracts_csv"]
            args.output_dir = str(Path(args.output_dir).resolve() / "replay")
            _run_replay(args)
        return 0
    raise SystemExit(f"Unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
