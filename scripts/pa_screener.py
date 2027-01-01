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
from datetime import date, timedelta
import json
from pathlib import Path
import sys
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pa_research_screener.benchmark import (  # noqa: E402
    BenchmarkConfig,
    export_benchmark_bundle,
    run_rolling_blind_benchmark,
)
from pa_research_screener.nautilus_verifier import (  # noqa: E402
    NautilusPortfolioConfig,
    export_nautilus_verification_bundle,
    run_nautilus_portfolio_backtest,
    run_nautilus_walk_forward,
    verify_contracts_with_nautilus,
)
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
from pa_research_screener.selector import (  # noqa: E402
    STRATEGY_PROFILES,
    SelectionConfig,
    resolve_strategy_profile,
    select_candidates,
)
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
    fetch_nasdaq_earnings_calendar,
    fetch_universe_daily_ohlcv,
    save_fetched_universe_csv,
)
from pa_research_screener.cache_store import (  # noqa: E402
    DEFAULT_CACHE_DB,
    get_cache_stats,
    get_earliest_bar_dates,
    get_latest_bar_dates,
    import_csv_to_cache,
    load_cached_metadata,
    load_universe_from_cache,
    upsert_earnings_dates,
    upsert_universe_bars,
)
from pa_research_screener.market_context import (  # noqa: E402
    compute_market_and_sector_regimes,
    enrich_metadata_with_context,
)
from pa_research_screener.futu_oauth import (  # noqa: E402
    DEFAULT_FUTU_WEBAPI_URL,
    DEFAULT_OAUTH_TOKEN_FILE,
    DEFAULT_REDIRECT_PORT,
    run_interactive_oauth_login,
)
from pa_research_screener.universe import (  # noqa: E402
    ALL_CONTEXT_ETFS,
    SYMBOL_SECTOR_MAP,
    load_universe_symbols,
)


def _parse_csv_list(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or None


def _run_prepare(args: argparse.Namespace) -> Path:
    profile = resolve_strategy_profile(getattr(args, "strategy_profile", None))
    symbols = _parse_csv_list(args.symbols)
    patterns = _parse_csv_list(args.patterns)
    enabled_patterns = (
        tuple(p.upper() for p in patterns)
        if patterns
        else profile.enabled_patterns
    )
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
        enabled_patterns=enabled_patterns,
        max_phase=args.max_phase,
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
            include_weekly_panel=args.with_weekly_panel,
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

    profile = resolve_strategy_profile(getattr(args, "strategy_profile", None))
    rr_target = args.rr_target if args.rr_target is not None else profile.default_rr_target
    max_hold_bars = args.max_hold_bars if args.max_hold_bars is not None else profile.max_hold_bars
    cfg = SelectionConfig(
        top_k=args.top_k,
        min_space_r=args.min_space_r,
        min_confidence=args.min_confidence,
        enforce_hl_ema_gate=not args.no_hl_ema_gate,
        block_counter_weekly_mtf=profile.block_counter_weekly_mtf and (not args.allow_counter_weekly),
        block_counter_market_regime=profile.block_counter_market_regime and (not args.allow_counter_market),
        require_two_year_for_actionable=args.strict_2y,
        default_rr_target=rr_target,
        max_hold_bars=max_hold_bars,
        default_gap_policy=args.gap_policy,
        min_signal_body_ratio=profile.min_signal_body_ratio,
        min_signal_close_strength=profile.min_signal_close_strength,
        max_ema20_extension_atr=profile.max_ema20_extension_atr,
        require_strong_a_leg=profile.require_strong_a_leg,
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
        strategy_profile_name=profile.name,
        risk_per_trade_pct=profile.risk_per_trade_pct,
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

    profile = resolve_strategy_profile(getattr(args, "strategy_profile", None))
    patterns = _parse_csv_list(getattr(args, "patterns", None))
    enabled_patterns = (
        tuple(p.upper() for p in patterns) if patterns else profile.enabled_patterns
    )
    rr_target = args.rr_target if args.rr_target is not None else profile.default_rr_target

    market_state_override = None
    mc_path_arg = getattr(args, "market_context", None)
    mc_candidate = (
        Path(mc_path_arg).expanduser()
        if mc_path_arg
        else Path(args.reviews).resolve().parent / "market_context.json"
    )
    if mc_candidate.is_file():
        try:
            mc_payload = json.loads(mc_candidate.read_text(encoding="utf-8"))
            if isinstance(mc_payload, dict):
                market_state_override = str(mc_payload.get("market_state", "unknown")).strip().lower()
        except Exception:
            market_state_override = None

    cfg = WebSelectionConfig(
        top_k=args.top_k,
        min_space_r=args.min_space_r,
        min_confidence=args.min_confidence,
        min_avg_20d_dollar_volume_usd=args.min_dollar_volume,
        enforce_hl_ema_gate=not args.no_hl_ema_gate,
        block_counter_weekly_mtf=profile.block_counter_weekly_mtf and (not getattr(args, "allow_counter_weekly", False)),
        block_counter_market_regime=profile.block_counter_market_regime and (not getattr(args, "allow_counter_market", False)),
        enabled_patterns=enabled_patterns,
        require_two_year_for_actionable=args.strict_2y,
        default_rr_target=rr_target,
        max_hold_bars=profile.max_hold_bars,
        risk_per_trade_pct=profile.risk_per_trade_pct,
    )
    selected, all_evaluated = select_web_candidates(
        reviews,
        repo_root=REPO_ROOT,
        config=cfg,
        market_state_override=market_state_override,
    )
    as_of = args.as_of_date or (reviews[0].as_of_date if reviews else "unknown")
    out_dir = Path(args.output_dir).resolve() if args.output_dir else Path(args.reviews).resolve().parent
    bundle = export_web_selection_bundle(
        as_of_date=as_of,
        selected=selected,
        all_evaluated=all_evaluated,
        output_dir=out_dir,
    )
    print(
        json.dumps(
            {
                "stage": "web_select",
                "strategy_profile": profile.name,
                "market_state_override": market_state_override,
                **bundle,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return bundle


def _run_fetch_scan(args: argparse.Namespace) -> dict:
    """Stage 1 online read-only OHLCV fetch + patterns_registry pre-scan -> TradingView shortlist."""
    symbols = load_universe_symbols(
        symbols=_parse_csv_list(args.symbols),
        universe_file=args.universe_file,
        preset=args.preset,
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
            futu_host=args.futu_host,
            futu_port=args.futu_port,
            futu_private_key_path=args.futu_private_key,
            futu_webapi_url=args.futu_webapi_url,
            end_date=args.as_of_date,
            default_market=args.market_prefix,
        )
    except MarketFetchNetworkError as exc:
        fallback_plan = build_web_capture_plan(
            symbols=symbols[: args.max_candidates],
            site=args.site,
            as_of_date=args.as_of_date or "",
            screener_criteria="Fallback to TradingView Screener (market data source unreachable)",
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
        sample_errors = list(fetched.failed.items())[:5]
        detail = "; ".join(f"{sym}: {err}" for sym, err in sample_errors)
        raise SystemExit(f"fetch-scan retrieved zero valid symbols ({detail})")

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
        max_phase=args.max_phase,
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
                include_weekly_panel=args.with_weekly_panel,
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
    snap_map_fs = {snap.symbol: snap for snap in passed}
    for target in web_plan["targets"]:
        snap = snap_map_fs.get(target["symbol"])
        target["stage1_hints"] = hint_map.get(target["symbol"], [])
        if snap is not None:
            target["mtf_alignment"] = snap.mtf_alignment
            target["weekly_context"] = snap.weekly_context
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


def _run_futu_login(args: argparse.Namespace) -> dict:
    result = run_interactive_oauth_login(
        port=args.port,
        base_url=args.base_url,
        token_path=Path(args.token_file).expanduser(),
        open_browser=not args.no_browser,
        timeout_sec=args.timeout_sec,
    )
    print(json.dumps({"stage": "futu_login", **result}, ensure_ascii=False, indent=2))
    return result


def _run_cache_sync(args: argparse.Namespace) -> dict:
    """Sync local SQLite OHLCV cache incrementally from CSV or read-only online providers."""
    db_path = Path(args.cache_db).expanduser()
    sync_summary: dict = {"stage": "cache_sync", "cache_db": str(db_path.resolve())}

    if args.import_csv:
        imported = import_csv_to_cache(
            db_path,
            args.import_csv,
            symbols=_parse_csv_list(args.symbols),
            source_label=f"csv:{Path(args.import_csv).name}",
        )
        sync_summary["mode"] = "import_csv"
        sync_summary.update(imported)
    else:
        symbols = load_universe_symbols(
            symbols=_parse_csv_list(args.symbols),
            universe_file=args.universe_file,
            preset=args.preset,
            include_benchmarks=not args.no_benchmarks,
        )
        latest_dates = {} if args.full_refresh else get_latest_bar_dates(db_path, symbols)
        earliest_dates = get_earliest_bar_dates(db_path, symbols) if getattr(args, "backfill_before", None) else {}
        all_fresh_syms = [s for s in symbols if s not in latest_dates]
        if args.max_fresh is not None and args.max_fresh >= 0:
            fresh_syms = all_fresh_syms[: args.max_fresh]
        else:
            fresh_syms = all_fresh_syms
        remaining_uncached = len(all_fresh_syms) - len(fresh_syms)

        backfill_before = getattr(args, "backfill_before", None)
        all_backfill_syms: list[str] = []
        backfill_syms: list[str] = []
        if backfill_before:
            bf_cutoff = date.fromisoformat(backfill_before).isoformat()
            all_backfill_syms = [
                s for s in symbols if s in earliest_dates and earliest_dates[s] > bf_cutoff
            ]
            max_bf = getattr(args, "max_backfill", None)
            if max_bf is not None and max_bf >= 0:
                backfill_syms = all_backfill_syms[:max_bf]
            else:
                backfill_syms = all_backfill_syms
        remaining_backfill = len(all_backfill_syms) - len(backfill_syms)
        backfill_set = set(backfill_syms)

        if args.fresh_only:
            inc_syms = []
            skipped_up_to_date = len([s for s in symbols if s in latest_dates])
        elif args.as_of_date and not args.full_refresh:
            cutoff_str = date.fromisoformat(args.as_of_date).isoformat()
            inc_syms = [
                s for s in symbols
                if s in latest_dates and s not in backfill_set and latest_dates[s] < cutoff_str
            ]
            skipped_up_to_date = len(
                [s for s in symbols if s in latest_dates and s not in backfill_set and latest_dates[s] >= cutoff_str]
            )
        else:
            inc_syms = [s for s in symbols if s in latest_dates and s not in backfill_set]
            skipped_up_to_date = 0

        total_fetched = 0
        total_failed: dict[str, str] = {}
        rows_upserted = 0
        explicit_start = getattr(args, "start_date", None)

        if fresh_syms:
            res = fetch_universe_daily_ohlcv(
                fresh_syms,
                source=args.source,
                start_date=explicit_start,
                lookback_days=args.lookback_days,
                max_workers=args.workers,
                timeout_sec=args.timeout_sec,
                futu_host=args.futu_host,
                futu_port=args.futu_port,
                futu_private_key_path=args.futu_private_key,
                futu_webapi_url=args.futu_webapi_url,
                end_date=args.as_of_date,
                default_market=args.market_prefix,
            )
            written = upsert_universe_bars(db_path, res.universe, source_by_symbol=res.source_used)
            total_fetched += len(res.succeeded)
            total_failed.update(res.failed)
            rows_upserted += written["rows_upserted"]

        if backfill_syms:
            bf_start = explicit_start or backfill_before
            res_bf = fetch_universe_daily_ohlcv(
                backfill_syms,
                source=args.source,
                start_date=bf_start,
                end_date=args.as_of_date,
                lookback_days=args.lookback_days,
                max_workers=args.workers,
                timeout_sec=args.timeout_sec,
                futu_host=args.futu_host,
                futu_port=args.futu_port,
                futu_private_key_path=args.futu_private_key,
                futu_webapi_url=args.futu_webapi_url,
                default_market=args.market_prefix,
            )
            written_bf = upsert_universe_bars(db_path, res_bf.universe, source_by_symbol=res_bf.source_used)
            total_fetched += len(res_bf.succeeded)
            total_failed.update(res_bf.failed)
            rows_upserted += written_bf["rows_upserted"]

        if inc_syms:
            earliest_latest = min(latest_dates[s] for s in inc_syms)
            delta_start = (date.fromisoformat(earliest_latest) - timedelta(days=5)).isoformat()
            res_inc = fetch_universe_daily_ohlcv(
                inc_syms,
                source=args.source,
                start_date=delta_start,
                end_date=args.as_of_date,
                lookback_days=args.lookback_days,
                max_workers=args.workers,
                timeout_sec=args.timeout_sec,
                futu_host=args.futu_host,
                futu_port=args.futu_port,
                futu_private_key_path=args.futu_private_key,
                futu_webapi_url=args.futu_webapi_url,
                default_market=args.market_prefix,
            )
            written_inc = upsert_universe_bars(
                db_path, res_inc.universe, source_by_symbol=res_inc.source_used
            )
            total_fetched += len(res_inc.succeeded)
            total_failed.update(res_inc.failed)
            rows_upserted += written_inc["rows_upserted"]

        sync_summary.update(
            {
                "mode": "online_incremental" if not args.full_refresh else "online_full",
                "requested_symbols": len(symbols),
                "fresh_symbols": len(fresh_syms),
                "remaining_uncached_symbols": remaining_uncached,
                "backfill_symbols": len(backfill_syms),
                "remaining_backfill_symbols": remaining_backfill,
                "incremental_symbols": len(inc_syms),
                "skipped_up_to_date": skipped_up_to_date,
                "fetched_symbols": total_fetched,
                "failed_symbols": len(total_failed),
                "rows_upserted": rows_upserted,
            }
        )

    if args.fetch_earnings:
        earnings_map = fetch_nasdaq_earnings_calendar(
            start_date=args.as_of_date,
            days=args.earnings_days,
            timeout_sec=args.timeout_sec,
        )
        sync_summary["earnings_updated"] = upsert_earnings_dates(
            db_path, earnings_map, sector_map=SYMBOL_SECTOR_MAP
        )

    sync_summary["cache_stats"] = get_cache_stats(db_path)
    print(json.dumps(sync_summary, ensure_ascii=False, indent=2))
    return sync_summary


def _run_cache_scan(args: argparse.Namespace) -> dict:
    """Fast local SQLite Stage 1 scan with causal SPY/QQQ/IWM + sector ETF context."""
    db_path = Path(args.cache_db).expanduser()
    explicit_symbols = _parse_csv_list(args.symbols)
    if explicit_symbols or args.universe_file:
        target_symbols = load_universe_symbols(
            symbols=explicit_symbols,
            universe_file=args.universe_file,
            include_benchmarks=False,
        )
        load_syms = sorted(set(target_symbols) | set(ALL_CONTEXT_ETFS))
    elif args.preset != "all":
        target_symbols = load_universe_symbols(preset=args.preset, include_benchmarks=False)
        load_syms = sorted(set(target_symbols) | set(ALL_CONTEXT_ETFS))
    else:
        target_symbols = None
        load_syms = None

    loaded = load_universe_from_cache(db_path, symbols=load_syms, as_of_date=args.as_of_date)
    if not loaded:
        raise SystemExit(f"No cached bars found in {db_path} <= {args.as_of_date or 'latest'}")

    as_of_ts = resolve_as_of_date(loaded, args.as_of_date)
    as_of_str = as_of_ts.strftime("%Y-%m-%d")

    context_full = compute_market_and_sector_regimes(loaded, as_of_ts)
    context_public = {k: v for k, v in context_full.items() if not k.startswith("_")}

    etf_set = set(ALL_CONTEXT_ETFS)
    if target_symbols is not None:
        scan_universe = {s: loaded[s] for s in target_symbols if s in loaded}
    else:
        non_etf = {s: df for s, df in loaded.items() if s not in etf_set}
        scan_universe = non_etf if non_etf else loaded

    cached_meta = load_cached_metadata(db_path, as_of_date=as_of_ts)
    csv_meta = load_metadata_csv(args.metadata, as_of_date=as_of_ts)
    merged_meta = {**cached_meta, **csv_meta}
    enriched_meta = enrich_metadata_with_context(list(scan_universe.keys()), merged_meta, context_full)

    profile = resolve_strategy_profile(getattr(args, "strategy_profile", None))
    patterns = _parse_csv_list(args.patterns)
    enabled_patterns = (
        tuple(p.upper() for p in patterns)
        if patterns
        else profile.enabled_patterns
    )
    cfg = PrefilterConfig(
        min_bars=args.min_bars,
        require_two_year_context=args.strict_2y,
        min_avg_20d_dollar_volume_usd=args.min_dollar_volume,
        exclude_earnings_3_sessions=not args.allow_earnings,
        require_pattern_hint=not args.include_no_hint,
        max_candidates=args.max_candidates,
        enabled_patterns=enabled_patterns,
        max_phase=args.max_phase,
    )
    passed, all_snaps = run_prefilter(
        scan_universe,
        as_of_ts,
        repo_root=REPO_ROOT,
        metadata_by_symbol=enriched_meta,
        config=cfg,
    )

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx_path = out_dir / "market_context.json"
    ctx_path.write_text(json.dumps(context_public, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    charts_dir = out_dir / "review_charts"
    packet_items: list[tuple[QuantSnapshot, str, str]] = []
    for snap in passed:
        if not args.no_charts:
            chart_path = charts_dir / f"{snap.symbol}_{snap.as_of_date}.png"
            sha = render_review_chart(
                snap.symbol,
                scan_universe[snap.symbol],
                as_of_ts,
                chart_path,
                daily_window=args.daily_window,
                local_window=args.local_window,
                include_weekly_panel=args.with_weekly_panel,
            )
            rel_chart = str(chart_path.relative_to(out_dir)).replace("\\", "/")
        else:
            rel_chart, sha = "", ""
        packet_items.append((snap, rel_chart, sha))

    packet = build_vision_packet(
        as_of_date=as_of_str,
        price_source=str(db_path.resolve()),
        items=packet_items,
        config_summary={
            "cache_db": str(db_path.resolve()),
            "scanned_symbols": len(scan_universe),
            "analyzed_symbols": len(all_snaps),
            "passed_shortlist": len(passed),
            "overall_market_bias": context_public["overall_market_bias"],
            "market_permission": context_public["permission"],
            "min_avg_20d_dollar_volume_usd": cfg.min_avg_20d_dollar_volume_usd,
        },
    )
    packet_path = out_dir / "vision_packet.json"
    packet_path.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    shortlist_symbols = [snap.symbol for snap in passed]
    web_plan = build_web_capture_plan(
        symbols=shortlist_symbols,
        site=args.site,
        as_of_date=as_of_str,
        screener_criteria=(
            f"SQLite cache Stage 1 shortlist ({len(shortlist_symbols)} of {len(scan_universe)} scanned; "
            f"market={context_public['overall_market_bias']}/{context_public['permission']})"
        ),
    )
    snap_map = {snap.symbol: snap for snap in passed}
    for target in web_plan["targets"]:
        snap = snap_map.get(target["symbol"])
        if snap is not None:
            target["sector"] = snap.metadata.sector
            target["sector_state"] = snap.metadata.sector_state
            target["market_state"] = snap.metadata.market_state
            target["earnings_within_3_sessions"] = snap.metadata.earnings_within_3_sessions
            target["mtf_alignment"] = snap.mtf_alignment
            target["weekly_context"] = snap.weekly_context
            target["stage1_hints"] = [
                {
                    "pattern": h.pattern,
                    "internal_label": h.internal_label,
                    "direction": h.direction,
                    "score": h.score,
                    "rationale": h.rationale,
                }
                for h in snap.pattern_hints[:3]
            ]
    web_plan["market_context"] = context_public
    plan_path = out_dir / "web_capture_plan.json"
    plan_path.write_text(json.dumps(web_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Generate one-shot Stage 1/3 quick daily brief (heuristic preview for immediate triage)
    brief_path = None
    if getattr(args, "export_brief", True):
        heuristic_reviews = run_heuristic_baseline_reviewer(packet)
        sel_cfg = SelectionConfig(
            top_k=min(max(1, args.max_candidates), 10),
            block_counter_weekly_mtf=profile.block_counter_weekly_mtf,
            block_counter_market_regime=profile.block_counter_market_regime,
            default_rr_target=profile.default_rr_target,
            max_hold_bars=profile.max_hold_bars,
            min_signal_body_ratio=profile.min_signal_body_ratio,
            min_signal_close_strength=profile.min_signal_close_strength,
            max_ema20_extension_atr=profile.max_ema20_extension_atr,
            require_strong_a_leg=profile.require_strong_a_leg,
        )
        sel_top, sel_all = select_candidates(
            scan_universe,
            snap_map,
            heuristic_reviews,
            review_chart_paths={s.symbol: rc for s, rc, _ in packet_items},
            config=sel_cfg,
        )
        brief_bundle = export_selection_bundle(
            as_of_date=as_of_str,
            universe=scan_universe,
            selected=sel_top,
            all_evaluated=sel_all,
            output_dir=out_dir / "quick_brief",
            render_charts=False,
            max_hold_bars=profile.max_hold_bars,
            strategy_profile_name=profile.name,
            risk_per_trade_pct=profile.risk_per_trade_pct,
        )
        brief_path = brief_bundle["selection_report_md"]

    summary = {
        "stage": "cache_scan",
        "strategy_profile": profile.name,
        "as_of_date": as_of_str,
        "overall_market_bias": context_public["overall_market_bias"],
        "market_permission": context_public["permission"],
        "scanned_symbols": len(scan_universe),
        "shortlisted_for_tradingview": len(passed),
        "shortlist_symbols": shortlist_symbols,
        "market_context_json": str(ctx_path),
        "web_capture_plan": str(plan_path),
        "vision_packet": str(packet_path),
        "daily_brief_md": brief_path,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def _run_market_context(args: argparse.Namespace) -> dict:
    """Compute causal SPY/QQQ/IWM and Sector ETF background regimes <= as_of_date."""
    if args.prices:
        universe = load_ohlcv_universe(args.prices, symbols=list(ALL_CONTEXT_ETFS))
    else:
        universe = load_universe_from_cache(
            Path(args.cache_db).expanduser(),
            symbols=list(ALL_CONTEXT_ETFS),
            as_of_date=args.as_of_date,
        )
    if not universe:
        raise SystemExit("No benchmark/sector ETF bars found for market-context analysis.")
    as_of_ts = resolve_as_of_date(universe, args.as_of_date)
    context_full = compute_market_and_sector_regimes(universe, as_of_ts)
    context_public = {k: v for k, v in context_full.items() if not k.startswith("_")}
    if args.output:
        out_path = Path(args.output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(context_public, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"stage": "market_context", **context_public}, ensure_ascii=False, indent=2))
    return context_public


def _run_benchmark(args: argparse.Namespace) -> dict:
    """Run P2 rolling blind historical replay benchmark and calibration report."""
    symbols = _parse_csv_list(args.symbols)
    if args.prices:
        universe = load_ohlcv_universe(args.prices, symbols=symbols)
    else:
        universe = load_universe_from_cache(Path(args.cache_db).expanduser(), symbols=symbols)
    if not universe:
        raise SystemExit("No OHLCV bars loaded for benchmark.")

    profile = resolve_strategy_profile(getattr(args, "strategy_profile", None))
    metadata = load_metadata_csv(args.metadata) if args.metadata else {}
    patterns = _parse_csv_list(args.patterns)
    enabled_patterns = (
        tuple(p.upper() for p in patterns)
        if patterns
        else profile.enabled_patterns
    )
    rr_target = args.rr_target if args.rr_target is not None else profile.default_rr_target
    max_hold_bars = args.max_hold_bars if args.max_hold_bars is not None else profile.max_hold_bars
    cfg = BenchmarkConfig(
        step_bars=args.step_bars,
        min_history_bars=args.min_history_bars,
        min_future_bars=args.min_future_bars,
        start_date=args.start_date,
        end_date=args.end_date,
        max_dates=args.max_dates,
        max_phase=args.max_phase,
        enabled_patterns=enabled_patterns,
        min_avg_20d_dollar_volume_usd=args.min_dollar_volume,
        top_k_per_date=args.top_k,
        min_space_r=args.min_space_r,
        min_confidence=args.min_confidence,
        enforce_hl_ema_gate=not args.no_hl_ema_gate,
        block_counter_weekly_mtf=profile.block_counter_weekly_mtf and (not args.allow_counter_weekly),
        block_counter_market_regime=profile.block_counter_market_regime and (not args.allow_counter_market),
        require_two_year_for_actionable=args.strict_2y,
        default_rr_target=rr_target,
        max_hold_bars=max_hold_bars,
        gap_policy=args.gap_policy,
        min_signal_body_ratio=profile.min_signal_body_ratio,
        min_signal_close_strength=profile.min_signal_close_strength,
        max_ema20_extension_atr=profile.max_ema20_extension_atr,
        require_strong_a_leg=profile.require_strong_a_leg,
        cooldown_bars=args.cooldown_bars,
        mtf_filter=args.mtf_filter,
        commission=args.commission,
        spread=args.spread,
        cash=args.cash,
    )
    output = run_rolling_blind_benchmark(
        universe,
        repo_root=REPO_ROOT,
        metadata_by_symbol=metadata,
        config=cfg,
    )
    artifacts = export_benchmark_bundle(output, args.output_dir)
    summary = output["summary"]
    print(
        json.dumps(
            {
                "stage": "benchmark",
                "artifacts": artifacts,
                "benchmark_scope": summary["benchmark_scope"],
                "overall": summary["overall"],
                "trap_diagnostics": summary["trap_diagnostics"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return {"artifacts": artifacts, "summary": summary}


def _run_nautilus_verify(args: argparse.Namespace) -> dict:
    """Run independent NautilusTrader cross-engine parity audit and multi-stock portfolio backtest."""
    symbols = _parse_csv_list(args.symbols)
    if args.prices:
        universe = load_ohlcv_universe(args.prices, symbols=symbols)
    else:
        universe = load_universe_from_cache(Path(args.cache_db).expanduser(), symbols=symbols)
    if not universe:
        raise SystemExit("No OHLCV bars loaded for nautilus-verify.")

    profile = resolve_strategy_profile(getattr(args, "strategy_profile", None))
    rr_target = args.rr_target if args.rr_target is not None else profile.default_rr_target
    max_hold_bars = args.max_hold_bars if args.max_hold_bars is not None else profile.max_hold_bars
    entry_expiry_bars = (
        args.entry_expiry_bars if args.entry_expiry_bars is not None else profile.entry_expiry_bars
    )
    risk_per_trade_pct = (
        args.risk_per_trade_pct if args.risk_per_trade_pct is not None else profile.risk_per_trade_pct
    )
    max_open_positions = (
        args.max_open_positions if args.max_open_positions is not None else profile.max_open_positions
    )
    bt_results = None
    if args.contracts:
        contracts = load_ai_replay_contracts(args.contracts)
        if args.baseline_results and Path(args.baseline_results).is_file():
            import pandas as pd  # noqa: PLC0415
            bt_results = pd.read_csv(args.baseline_results).to_dict(orient="records")
    else:
        metadata = load_metadata_csv(args.metadata) if args.metadata else {}
        patterns = _parse_csv_list(args.patterns)
        enabled_patterns = (
            tuple(p.upper() for p in patterns)
            if patterns
            else profile.enabled_patterns
        )
        bm_cfg = BenchmarkConfig(
            step_bars=args.step_bars,
            min_history_bars=args.min_history_bars,
            min_future_bars=args.min_future_bars,
            start_date=args.start_date,
            end_date=args.end_date,
            max_dates=args.max_dates,
            max_phase=args.max_phase,
            enabled_patterns=enabled_patterns,
            min_avg_20d_dollar_volume_usd=args.min_dollar_volume,
            top_k_per_date=args.top_k,
            min_space_r=args.min_space_r,
            min_confidence=args.min_confidence,
            enforce_hl_ema_gate=not args.no_hl_ema_gate,
            block_counter_weekly_mtf=profile.block_counter_weekly_mtf and (not args.allow_counter_weekly),
            block_counter_market_regime=profile.block_counter_market_regime and (not args.allow_counter_market),
            require_two_year_for_actionable=args.strict_2y,
            default_rr_target=rr_target,
            max_hold_bars=max_hold_bars,
            gap_policy=args.gap_policy,
            min_signal_body_ratio=profile.min_signal_body_ratio,
            min_signal_close_strength=profile.min_signal_close_strength,
            max_ema20_extension_atr=profile.max_ema20_extension_atr,
            require_strong_a_leg=profile.require_strong_a_leg,
            cooldown_bars=args.cooldown_bars,
            mtf_filter=args.mtf_filter,
        )
        bm_out = run_rolling_blind_benchmark(
            universe,
            repo_root=REPO_ROOT,
            metadata_by_symbol=metadata,
            config=bm_cfg,
        )
        contracts = bm_out["contracts"]
        bt_results = bm_out["results"]

    parity_out = None
    if not args.skip_parity:
        parity_out = verify_contracts_with_nautilus(
            contracts,
            universe,
            backtesting_results=bt_results,
            commission=args.parity_commission,
            respect_gap_skip=not args.allow_gap_fill,
        )

    port_cfg = NautilusPortfolioConfig(
        initial_cash=args.initial_cash,
        risk_per_trade_pct=risk_per_trade_pct,
        max_position_pct=args.max_position_pct,
        max_open_positions=max_open_positions,
        max_per_sector=args.max_per_sector,
        allow_short=not args.long_only,
        commission_bps=args.commission_bps,
        slippage_bps=args.slippage_bps,
        entry_expiry_bars=entry_expiry_bars,
        respect_gap_skip=not args.allow_gap_fill,
        benchmark_symbol=args.benchmark_symbol.upper(),
        bootstrap_iterations=args.bootstrap_iterations,
        breakeven_at_r=(
            args.breakeven_at_r if args.breakeven_at_r is not None else profile.breakeven_at_r
        ),
        partial_take_profit_r=(
            args.partial_tp_r if args.partial_tp_r is not None else profile.partial_take_profit_r
        ),
        partial_take_profit_frac=(
            args.partial_tp_frac if args.partial_tp_frac is not None else profile.partial_take_profit_frac
        ),
        trail_ema20_after_r=(
            args.trail_ema20_after_r
            if args.trail_ema20_after_r is not None
            else profile.trail_ema20_after_r
        ),
        exit_before_earnings_sessions=(
            args.exit_before_earnings
            if args.exit_before_earnings is not None
            else profile.exit_before_earnings_sessions
        ),
    )
    earnings_map_nt: dict[str, list[str]] = {}
    if port_cfg.exit_before_earnings_sessions is not None and not args.prices:
        latest_dt_nt = max(df.index[-1] for df in universe.values() if not df.empty)
        cached_meta_nt = load_cached_metadata(Path(args.cache_db).expanduser(), as_of_date=latest_dt_nt)
        for esym, emeta in cached_meta_nt.items():
            if emeta.next_earnings_date:
                earnings_map_nt[esym] = [emeta.next_earnings_date]

    portfolio_out = run_nautilus_portfolio_backtest(
        contracts,
        universe,
        config=port_cfg,
        earnings_dates_by_symbol=earnings_map_nt or None,
    )
    walk_forward_out = None
    if getattr(args, "walk_forward", False):
        walk_forward_out = run_nautilus_walk_forward(
            contracts,
            universe,
            config=port_cfg,
            n_folds=args.walk_forward_folds,
            earnings_dates_by_symbol=earnings_map_nt or None,
        )
    artifacts = export_nautilus_verification_bundle(
        args.output_dir,
        portfolio_output=portfolio_out,
        parity_output=parity_out,
        walk_forward_output=walk_forward_out,
        render_tearsheet=not getattr(args, "no_tearsheet", False),
    )
    print(
        json.dumps(
            {
                "stage": "nautilus_verify",
                "strategy_profile": profile.name,
                "artifacts": artifacts,
                "parity_summary": parity_out["summary"] if parity_out else None,
                "portfolio_metrics": portfolio_out["portfolio_metrics"],
                "trade_summary": portfolio_out["trade_summary"],
                "bootstrap_monte_carlo": portfolio_out["bootstrap_monte_carlo"],
                "walk_forward": walk_forward_out,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return {
        "artifacts": artifacts,
        "parity": parity_out,
        "portfolio": portfolio_out,
        "walk_forward": walk_forward_out,
    }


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
    p_prep.add_argument("--strategy-profile", choices=sorted(STRATEGY_PROFILES.keys()), default="default")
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
    p_prep.add_argument("--max-phase", type=int, choices=[1, 2], default=2, help="Pattern phase (1=core 5, 2=all 16)")
    p_prep.add_argument("--with-weekly-panel", action="store_true", help="Include causal Weekly top panel in PNG charts")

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
    p_sel.add_argument("--strategy-profile", choices=sorted(STRATEGY_PROFILES.keys()), default="default")
    p_sel.add_argument("--no-hl-ema-gate", action="store_true")
    p_sel.add_argument("--allow-counter-weekly", action="store_true", help="Do not gate out counter-Weekly MTF setups")
    p_sel.add_argument("--allow-counter-market", action="store_true", help="Do not gate out counter-Market Regime setups")
    p_sel.add_argument("--strict-2y", action="store_true")
    p_sel.add_argument("--rr-target", type=float, default=None)
    p_sel.add_argument("--max-hold-bars", type=int, default=None)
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
    p_run.add_argument("--max-phase", type=int, choices=[1, 2], default=2)
    p_run.add_argument("--with-weekly-panel", action="store_true")
    p_run.add_argument("--reviewer", choices=["heuristic", "external"], default="heuristic")
    p_run.add_argument("--vision-cmd", default=None)
    p_run.add_argument("--timeout-sec", type=int, default=300)
    p_run.add_argument("--top-k", type=int, default=5)
    p_run.add_argument("--min-space-r", type=float, default=1.0)
    p_run.add_argument("--min-confidence", type=float, default=0.45)
    p_run.add_argument("--strategy-profile", choices=sorted(STRATEGY_PROFILES.keys()), default="default")
    p_run.add_argument("--no-hl-ema-gate", action="store_true")
    p_run.add_argument("--allow-counter-weekly", action="store_true")
    p_run.add_argument("--allow-counter-market", action="store_true")
    p_run.add_argument("--rr-target", type=float, default=None)
    p_run.add_argument("--max-hold-bars", type=int, default=None)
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
    p_ws.add_argument("--market-context", default=None, help="Optional market_context.json for causal macro regime gate")
    p_ws.add_argument("--patterns", default=None, help="Optional comma-separated enabled pattern allowlist")
    p_ws.add_argument("--strategy-profile", choices=sorted(STRATEGY_PROFILES.keys()), default="default")
    p_ws.add_argument("--top-k", type=int, default=5)
    p_ws.add_argument("--min-space-r", type=float, default=1.0)
    p_ws.add_argument("--min-confidence", type=float, default=0.45)
    p_ws.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_ws.add_argument("--no-hl-ema-gate", action="store_true")
    p_ws.add_argument("--allow-counter-weekly", action="store_true")
    p_ws.add_argument("--allow-counter-market", action="store_true")
    p_ws.add_argument("--strict-2y", action="store_true")
    p_ws.add_argument("--rr-target", type=float, default=None)
    p_ws.add_argument("--allow-missing-screenshots", action="store_true")

    # --- fetch-scan (read-only online OHLCV universe pre-scan -> TradingView shortlist) ---
    p_fs = sub.add_parser(
        "fetch-scan",
        help="Read-only online OHLCV fetch + patterns_registry Stage 1 scan -> TradingView shortlist",
    )
    p_fs.add_argument("--output-dir", required=True)
    p_fs.add_argument("--as-of-date", default=None, help="Completed Daily bar cutoff YYYY-MM-DD")
    p_fs.add_argument("--symbols", default=None, help="Optional comma-separated tickers (defaults to US liquid universe)")
    p_fs.add_argument("--universe-file", default=None, help="Optional text/CSV or TradingView watchlist file")
    p_fs.add_argument("--preset", choices=["core160", "expanded"], default="core160")
    p_fs.add_argument("--metadata", default=None, help="Optional earnings/market-cap metadata CSV")
    p_fs.add_argument("--patterns", default=None, help="Comma-separated enabled pattern codes")
    p_fs.add_argument(
        "--source",
        choices=["auto", "futu_webapi", "tiingo", "polygon", "futu", "yahoo", "stooq"],
        default="auto",
    )
    p_fs.add_argument("--futu-webapi-url", default=None, help="Futu WebAPI base URL (default https://webapi.futunn.com)")
    p_fs.add_argument("--futu-private-key", default=None, help="Path to Futu RSA/Ed25519 PEM private key (or env FUTU_PRIVATE_KEY_PATH)")
    p_fs.add_argument("--futu-host", default=None, help="Futu OpenD host (default env FUTU_OPEND_HOST or 127.0.0.1)")
    p_fs.add_argument("--futu-port", type=int, default=None, help="Futu OpenD port (default env FUTU_OPEND_PORT or 11111)")
    p_fs.add_argument("--market-prefix", default="US", help="Default market prefix for Futu codes (e.g. US, HK)")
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
    p_fs.add_argument("--max-phase", type=int, choices=[1, 2], default=2)
    p_fs.add_argument("--with-weekly-panel", action="store_true")

    # --- futu-login (OAuth 2.1 + PKCE interactive login with auto-refresh store) ---
    p_fl = sub.add_parser(
        "futu-login",
        help="Run Futu OpenAPI OAuth 2.1 + PKCE browser login and save auto-refreshing token locally",
    )
    p_fl.add_argument("--port", type=int, default=DEFAULT_REDIRECT_PORT)
    p_fl.add_argument("--base-url", default=DEFAULT_FUTU_WEBAPI_URL)
    p_fl.add_argument("--token-file", default=str(DEFAULT_OAUTH_TOKEN_FILE))
    p_fl.add_argument("--no-browser", action="store_true", help="Print authorize URL without auto-opening browser")
    p_fl.add_argument("--timeout-sec", type=int, default=300)

    # --- cache-sync (incremental local SQLite OHLCV & earnings sync) ---
    p_cs = sub.add_parser(
        "cache-sync",
        help="Incrementally sync Daily OHLCV (and optional Nasdaq earnings calendar) into local SQLite cache",
    )
    p_cs.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB), help="Path to local SQLite cache file")
    p_cs.add_argument("--import-csv", default=None, help="Seed/update cache offline from a local CSV/Parquet/dir")
    p_cs.add_argument("--symbols", default=None, help="Optional comma-separated tickers")
    p_cs.add_argument("--universe-file", default=None, help="Optional text/CSV or TradingView watchlist export")
    p_cs.add_argument("--preset", choices=["core160", "expanded", "benchmarks"], default="expanded")
    p_cs.add_argument("--no-benchmarks", action="store_true", help="Do not auto-include SPY/QQQ/IWM + sector ETFs")
    p_cs.add_argument(
        "--source",
        choices=["auto", "futu_webapi", "tiingo", "polygon", "futu", "yahoo", "stooq"],
        default="auto",
    )
    p_cs.add_argument("--as-of-date", default=None, help="Upper date cutoff YYYY-MM-DD")
    p_cs.add_argument("--start-date", default=None, help="Explicit lower date bound YYYY-MM-DD for fresh/backfill fetches (e.g. 2018-01-01)")
    p_cs.add_argument("--lookback-days", type=int, default=900)
    p_cs.add_argument("--max-fresh", type=int, default=None, help="Cap uncached symbols fetched per run (e.g. 45 for Tiingo free 50/hr)")
    p_cs.add_argument("--backfill-before", default=None, help="Extend cached symbols whose earliest bar is after YYYY-MM-DD back to --start-date/--backfill-before")
    p_cs.add_argument("--max-backfill", type=int, default=None, help="Cap cached symbols backfilled per run")
    p_cs.add_argument("--fresh-only", action="store_true", help="Only fetch uncached fresh symbols; skip incremental updates")
    p_cs.add_argument("--full-refresh", action="store_true", help="Refetch full lookback instead of incremental delta")
    p_cs.add_argument("--fetch-earnings", action="store_true", help="Also sync upcoming Nasdaq public earnings dates")
    p_cs.add_argument("--earnings-days", type=int, default=7)
    p_cs.add_argument("--futu-webapi-url", default=None)
    p_cs.add_argument("--futu-private-key", default=None)
    p_cs.add_argument("--futu-host", default=None)
    p_cs.add_argument("--futu-port", type=int, default=None)
    p_cs.add_argument("--market-prefix", default="US")
    p_cs.add_argument("--workers", type=int, default=6)
    p_cs.add_argument("--timeout-sec", type=float, default=15.0)

    # --- cache-scan (fast local SQLite Stage 1 scan with SPY/QQQ/IWM + sector context) ---
    p_ck = sub.add_parser(
        "cache-scan",
        help="Run fast Stage 1 Brooks pre-scan from local SQLite cache with SPY/QQQ/IWM & sector ETF context",
    )
    p_ck.add_argument("--output-dir", required=True)
    p_ck.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB))
    p_ck.add_argument("--as-of-date", default=None, help="Strict causal cutoff YYYY-MM-DD")
    p_ck.add_argument("--symbols", default=None)
    p_ck.add_argument("--universe-file", default=None)
    p_ck.add_argument("--preset", choices=["all", "core160", "expanded"], default="all")
    p_ck.add_argument("--metadata", default=None, help="Optional metadata CSV merged on top of cached metadata")
    p_ck.add_argument("--patterns", default=None)
    p_ck.add_argument("--strategy-profile", choices=sorted(STRATEGY_PROFILES.keys()), default="default")
    p_ck.add_argument("--site", choices=["tradingview", "finviz", "stockcharts", "yahoo"], default="tradingview")
    p_ck.add_argument("--min-bars", type=int, default=60)
    p_ck.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_ck.add_argument("--strict-2y", action="store_true")
    p_ck.add_argument("--allow-earnings", action="store_true")
    p_ck.add_argument("--include-no-hint", action="store_true")
    p_ck.add_argument("--max-candidates", type=int, default=15)
    p_ck.add_argument("--daily-window", type=int, default=504)
    p_ck.add_argument("--local-window", type=int, default=120)
    p_ck.add_argument("--no-charts", action="store_true")
    p_ck.add_argument("--max-phase", type=int, choices=[1, 2], default=2)
    p_ck.add_argument("--with-weekly-panel", action="store_true")

    # --- market-context (causal SPY/QQQ/IWM + Sector ETF background) ---
    p_mc = sub.add_parser(
        "market-context",
        help="Inspect causal SPY/QQQ/IWM and Sector ETF regimes <= as_of_date",
    )
    p_mc.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB))
    p_mc.add_argument("--prices", default=None, help="Optional local OHLCV CSV/Parquet/dir instead of cache DB")
    p_mc.add_argument("--as-of-date", default=None)
    p_mc.add_argument("--output", default=None, help="Optional output JSON path")

    # --- benchmark (P2 rolling blind replay calibration across patterns & MTF) ---
    p_bm = sub.add_parser(
        "benchmark",
        help="Run strictly causal rolling blind replay calibration across historical cutoffs",
    )
    p_bm.add_argument("--output-dir", required=True, help="Output directory for calibration CSV/JSON/MD")
    p_bm.add_argument("--prices", default=None, help="Historical OHLCV CSV/Parquet/dir (uses --cache-db if omitted)")
    p_bm.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB))
    p_bm.add_argument("--metadata", default=None)
    p_bm.add_argument("--symbols", default=None)
    p_bm.add_argument("--patterns", default=None)
    p_bm.add_argument("--max-phase", type=int, choices=[1, 2], default=2)
    p_bm.add_argument("--step-bars", type=int, default=5, help="Trading days between rolling cutoffs")
    p_bm.add_argument("--min-history-bars", type=int, default=80)
    p_bm.add_argument("--min-future-bars", type=int, default=16)
    p_bm.add_argument("--start-date", default=None)
    p_bm.add_argument("--end-date", default=None)
    p_bm.add_argument("--max-dates", type=int, default=None)
    p_bm.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_bm.add_argument("--top-k", type=int, default=5)
    p_bm.add_argument("--min-space-r", type=float, default=1.0)
    p_bm.add_argument("--min-confidence", type=float, default=0.45)
    p_bm.add_argument("--strategy-profile", choices=sorted(STRATEGY_PROFILES.keys()), default="default")
    p_bm.add_argument("--no-hl-ema-gate", action="store_true")
    p_bm.add_argument("--allow-counter-weekly", action="store_true", help="Include counter-Weekly MTF setups in benchmark")
    p_bm.add_argument("--allow-counter-market", action="store_true", help="Include counter-Market Regime setups in benchmark")
    p_bm.add_argument("--strict-2y", action="store_true")
    p_bm.add_argument("--rr-target", type=float, default=None)
    p_bm.add_argument("--max-hold-bars", type=int, default=None)
    p_bm.add_argument("--gap-policy", choices=["skip", "accept_open", "flag_only"], default="skip")
    p_bm.add_argument("--cooldown-bars", type=int, default=10)
    p_bm.add_argument("--mtf-filter", default=None, help="Optional Weekly-Daily alignment filter (e.g. aligned)")
    p_bm.add_argument("--commission", type=float, default=0.0)
    p_bm.add_argument("--spread", type=float, default=0.0)
    p_bm.add_argument("--cash", type=float, default=1_000_000.0)

    # --- nautilus-verify (independent NautilusTrader cross-engine parity & multi-stock portfolio backtest) ---
    p_nt = sub.add_parser(
        "nautilus-verify",
        help="Verify frozen contracts or rolling blind screening in independent NautilusTrader engine",
    )
    p_nt.add_argument("--output-dir", required=True, help="Output directory for parity & portfolio reports")
    p_nt.add_argument("--contracts", default=None, help="Optional pre-generated benchmark_contracts.csv / ai_replay_contracts.csv")
    p_nt.add_argument("--baseline-results", default=None, help="Optional pre-generated benchmark_results.csv for parity comparison")
    p_nt.add_argument("--prices", default=None, help="Historical OHLCV CSV/Parquet/SQLite/dir (uses --cache-db if omitted)")
    p_nt.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB))
    p_nt.add_argument("--metadata", default=None)
    p_nt.add_argument("--symbols", default=None)
    p_nt.add_argument("--patterns", default=None)
    p_nt.add_argument("--max-phase", type=int, choices=[1, 2], default=2)
    p_nt.add_argument("--step-bars", type=int, default=5)
    p_nt.add_argument("--min-history-bars", type=int, default=80)
    p_nt.add_argument("--min-future-bars", type=int, default=16)
    p_nt.add_argument("--start-date", default=None)
    p_nt.add_argument("--end-date", default=None)
    p_nt.add_argument("--max-dates", type=int, default=None)
    p_nt.add_argument("--min-dollar-volume", type=float, default=50_000_000.0)
    p_nt.add_argument("--top-k", type=int, default=5)
    p_nt.add_argument("--min-space-r", type=float, default=1.0)
    p_nt.add_argument("--min-confidence", type=float, default=0.45)
    p_nt.add_argument("--strategy-profile", choices=sorted(STRATEGY_PROFILES.keys()), default="default")
    p_nt.add_argument("--no-hl-ema-gate", action="store_true")
    p_nt.add_argument("--allow-counter-weekly", action="store_true")
    p_nt.add_argument("--allow-counter-market", action="store_true")
    p_nt.add_argument("--strict-2y", action="store_true")
    p_nt.add_argument("--rr-target", type=float, default=None)
    p_nt.add_argument("--max-hold-bars", type=int, default=None)
    p_nt.add_argument("--gap-policy", choices=["skip", "accept_open", "flag_only"], default="skip")
    p_nt.add_argument("--cooldown-bars", type=int, default=10)
    p_nt.add_argument("--mtf-filter", default=None)
    p_nt.add_argument("--skip-parity", action="store_true", help="Skip per-contract backtesting.py parity audit")
    p_nt.add_argument("--parity-commission", type=float, default=0.0)
    p_nt.add_argument("--initial-cash", type=float, default=100_000.0)
    p_nt.add_argument("--risk-per-trade-pct", type=float, default=None)
    p_nt.add_argument("--max-position-pct", type=float, default=0.20)
    p_nt.add_argument("--max-open-positions", type=int, default=None)
    p_nt.add_argument("--max-per-sector", type=int, default=2)
    p_nt.add_argument("--long-only", action="store_true", help="Restrict portfolio simulation to long setups only")
    p_nt.add_argument("--commission-bps", type=float, default=2.0)
    p_nt.add_argument("--slippage-bps", type=float, default=5.0)
    p_nt.add_argument("--entry-expiry-bars", type=int, default=None)
    p_nt.add_argument("--allow-gap-fill", action="store_true", help="Allow Nautilus native open fill even when gap_policy=skip")
    p_nt.add_argument("--benchmark-symbol", default="SPY")
    p_nt.add_argument("--bootstrap-iterations", type=int, default=2000)
    p_nt.add_argument("--breakeven-at-r", type=float, default=None, help="Move resting stop to breakeven once bar reaches +N*R")
    p_nt.add_argument("--partial-tp-r", type=float, default=None, help="Scale out partial position at +N*R")
    p_nt.add_argument("--partial-tp-frac", type=float, default=None, help="Fraction of shares to scale out at partial TP (default 0.5)")
    p_nt.add_argument("--trail-ema20-after-r", type=float, default=None, help="Trail Daily EMA20 close stop once trade reaches +N*R")
    p_nt.add_argument("--exit-before-earnings", type=int, default=None, help="Proactively exit open position N sessions before cached earnings")
    p_nt.add_argument("--walk-forward", action="store_true", help="Run sequential chronological walk-forward OOS folds")
    p_nt.add_argument("--walk-forward-folds", type=int, default=4)
    p_nt.add_argument("--no-tearsheet", action="store_true", help="Skip rendering nautilus_tearsheet.png")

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
    if args.command == "futu-login":
        _run_futu_login(args)
        return 0
    if args.command == "cache-sync":
        _run_cache_sync(args)
        return 0
    if args.command == "cache-scan":
        _run_cache_scan(args)
        return 0
    if args.command == "market-context":
        _run_market_context(args)
        return 0
    if args.command == "benchmark":
        _run_benchmark(args)
        return 0
    if args.command == "nautilus-verify":
        _run_nautilus_verify(args)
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
