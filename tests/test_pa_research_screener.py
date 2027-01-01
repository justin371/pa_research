"""Unit, zero-lookahead, boundary, and end-to-end tests for pa_research_screener."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import pandas as pd

from pa_research_screener.benchmark import (
    BenchmarkConfig,
    run_rolling_blind_benchmark,
)
from pa_research_screener.cache_store import (
    get_cache_stats,
    get_latest_bar_dates,
    import_csv_to_cache,
    load_cached_metadata,
    load_universe_from_cache,
    upsert_earnings_dates,
    upsert_universe_bars,
)
from pa_research_screener.chart_renderer import render_review_chart
from pa_research_screener.data_loader import (
    compute_earnings_within_3_sessions,
    load_ohlcv_universe,
)
from pa_research_screener.futu_oauth import (
    build_authorize_url,
    compute_pkce_challenge,
)
from pa_research_screener.market_context import (
    alignment_for_direction,
    compute_market_and_sector_regimes,
    enrich_metadata_with_context,
)
from pa_research_screener.market_fetch import (
    _build_futu_webapi_headers,
    normalize_futu_code,
    parse_futu_kline_df,
    parse_futu_webapi_kline_json,
    parse_nasdaq_earnings_json,
    parse_polygon_aggs_json,
    parse_stooq_csv,
    parse_tiingo_json,
    parse_yahoo_chart_json,
    strip_market_prefix,
)
from pa_research_screener.universe import (
    ALL_CONTEXT_ETFS,
    DEFAULT_US_LIQUID_UNIVERSE,
    EXPANDED_US_LIQUID_UNIVERSE,
    SYMBOL_SECTOR_MAP,
    get_symbol_sector,
    load_universe_symbols,
    normalize_watchlist_token,
)
from pa_research_screener.geometry import snap_trade_geometry
from pa_research_screener.models import (
    ALL_ACTIVE_PATTERNS,
    AiReplayContract,
    PHASE1_ACTIVE_PATTERNS,
    PHASE2_ACTIVE_PATTERNS,
    VisionReview,
)
from pa_research_screener.multi_timeframe import (
    analyze_weekly_context,
    evaluate_mtf_alignment,
    resample_daily_to_weekly_causal,
)
from pa_research_screener.patterns_registry import PATTERN_SPECS
from pa_research_screener.prefilter import PrefilterConfig, analyze_symbol_as_of
from pa_research_screener.replay_adapter import (
    AiReplayValidationError,
    build_ai_replay_summary,
    replay_ai_contract,
    validate_ai_contract,
)
from pa_research_screener.selector import SelectionConfig, select_candidates
from pa_research_screener.vision_protocol import (
    build_vision_packet,
    run_heuristic_baseline_reviewer,
    validate_vision_review,
)
from scripts import pa_screener


REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_PRICES_CSV = REPO_ROOT / "research" / "backtesting" / "hl_large_prices_2026-08-27.csv"


def _make_bars(
    closes: list[float],
    *,
    start: str = "2024-01-02",
    spread: float = 0.6,
    volume: float = 2_000_000.0,
    opens: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> pd.DataFrame:
    dates = pd.bdate_range(start=start, periods=len(closes))
    o_vals = opens if opens is not None else [closes[0], *closes[:-1]]
    h_vals = (
        highs
        if highs is not None
        else [max(o, c) + spread for o, c in zip(o_vals, closes)]
    )
    l_vals = (
        lows
        if lows is not None
        else [max(0.1, min(o, c) - spread) for o, c in zip(o_vals, closes)]
    )
    return pd.DataFrame(
        {
            "Open": o_vals,
            "High": h_vals,
            "Low": l_vals,
            "Close": closes,
            "Volume": [volume] * len(closes),
        },
        index=dates,
    )


def _make_bull_abc_series() -> pd.DataFrame:
    # 70 bars steady uptrend + strong bull A-leg + controlled 4-bar pullback + bull resumption bar.
    base = [50.0 + 0.35 * i for i in range(60)]
    # Strong A-leg: 5 consecutive strong bull bars (+11 pts)
    a_leg = [71.5, 73.8, 76.2, 78.5, 81.0]
    # Controlled B-leg pullback (3 bars down/sideways, small bodies) + resumption bar at cutoff
    pb_and_c = [79.8, 78.9, 78.6, 80.2]
    # Future bars after cutoff (to test zero lookahead)
    future = [82.0, 84.5, 86.0, 88.0, 90.0]
    closes = base + a_leg + pb_and_c + future
    opens = [closes[0], *closes[:-1]]
    # Ensure cutoff bar (index 68) is a clear bull resumption bar
    opens[68] = 78.7
    highs = [max(o, c) + 0.5 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 0.5 for o, c in zip(opens, closes)]
    return _make_bars(closes, opens=opens, highs=highs, lows=lows)


def _make_bull_bop_series() -> pd.DataFrame:
    # Sideways range 90..100 for 65 bars with a clear prior major swing high at ~100.5 around bar 35,
    # then strong breakout to 104.5 -> follow-through 106.0 -> pullback retesting 100.6 -> bull bounce 102.2.
    closes = []
    for i in range(65):
        val = 95.0 + 4.0 * np.sin(i / 5.0)
        closes.append(round(float(val), 2))
    # Force an explicit major swing high at bar 35
    closes[33:38] = [98.0, 99.2, 100.4, 99.0, 97.5]
    # Breakout & follow-through & pullback to boundary (~100.8) & resumption
    bo_and_pb = [99.8, 103.5, 105.2, 103.8, 102.0, 101.0, 102.8]
    closes.extend(bo_and_pb)
    opens = [closes[0], *closes[:-1]]
    opens[66] = 100.2  # strong bull breakout bar
    opens[71] = 101.1  # bull bounce at cutoff
    highs = [max(o, c) + 0.45 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 0.45 for o, c in zip(opens, closes)]
    highs[35] = 100.8
    lows[70] = 100.5
    return _make_bars(closes, opens=opens, highs=highs, lows=lows)


class PaResearchScreenerTests(unittest.TestCase):
    def test_zero_lookahead_features_chart_and_selection(self):
        bars = _make_bull_abc_series()
        cutoff_date = bars.index[68].strftime("%Y-%m-%d")

        # Perturb all future bars after cutoff_date wildly.
        perturbed = bars.copy()
        perturbed.iloc[69:, perturbed.columns.get_loc("Open")] *= 5.0
        perturbed.iloc[69:, perturbed.columns.get_loc("High")] *= 6.0
        perturbed.iloc[69:, perturbed.columns.get_loc("Low")] *= 0.2
        perturbed.iloc[69:, perturbed.columns.get_loc("Close")] *= 4.0

        cfg = PrefilterConfig(min_bars=50, min_avg_20d_dollar_volume_usd=1_000_000.0)
        snap_a = analyze_symbol_as_of("TEST", bars, cutoff_date, repo_root=REPO_ROOT, config=cfg)
        snap_b = analyze_symbol_as_of("TEST", perturbed, cutoff_date, repo_root=REPO_ROOT, config=cfg)
        self.assertIsNotNone(snap_a)
        self.assertIsNotNone(snap_b)
        assert snap_a is not None and snap_b is not None
        self.assertEqual(snap_a.to_dict(), snap_b.to_dict())

        with TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "c1.png"
            p2 = Path(tmp) / "c2.png"
            sha1 = render_review_chart("TEST", bars, cutoff_date, p1, daily_window=120, local_window=60)
            sha2 = render_review_chart("TEST", perturbed, cutoff_date, p2, daily_window=120, local_window=60)
            self.assertEqual(sha1, sha2)
            self.assertEqual(p1.read_bytes(), p2.read_bytes())

            pkt_a = build_vision_packet(
                as_of_date=cutoff_date,
                price_source="memory",
                items=[(snap_a, "c1.png", sha1)],
                config_summary={},
            )
            pkt_b = build_vision_packet(
                as_of_date=cutoff_date,
                price_source="memory",
                items=[(snap_b, "c2.png", sha2)],
                config_summary={},
            )
            rev_a = run_heuristic_baseline_reviewer(pkt_a)
            rev_b = run_heuristic_baseline_reviewer(pkt_b)
            self.assertEqual([r.to_dict() for r in rev_a], [r.to_dict() for r in rev_b])

            sel_a, _ = select_candidates({"TEST": bars}, {"TEST": snap_a}, rev_a)
            sel_b, _ = select_candidates({"TEST": perturbed}, {"TEST": snap_b}, rev_b)
            self.assertEqual([c.to_dict() for c in sel_a], [c.to_dict() for c in sel_b])

    def test_detects_bull_abc_and_bop_hints(self):
        abc_bars = _make_bull_abc_series()
        abc_cutoff = abc_bars.index[68].strftime("%Y-%m-%d")
        cfg = PrefilterConfig(min_bars=50, min_avg_20d_dollar_volume_usd=1_000_000.0)
        abc_snap = analyze_symbol_as_of("ABCX", abc_bars, abc_cutoff, repo_root=REPO_ROOT, config=cfg)
        self.assertIsNotNone(abc_snap)
        assert abc_snap is not None
        abc_patterns = {(h.pattern, h.direction) for h in abc_snap.pattern_hints}
        self.assertIn(("ABC_CONT", "long"), abc_patterns)
        self.assertEqual(abc_snap.ema20_slope, "up")
        self.assertEqual(abc_snap.ema50_slope, "up")

        bop_bars = _make_bull_bop_series()
        bop_cutoff = bop_bars.index[-1].strftime("%Y-%m-%d")
        bop_snap = analyze_symbol_as_of("BOPX", bop_bars, bop_cutoff, repo_root=REPO_ROOT, config=cfg)
        self.assertIsNotNone(bop_snap)
        assert bop_snap is not None
        bop_patterns = {(h.pattern, h.direction) for h in bop_snap.pattern_hints}
        self.assertIn(("BOP", "long"), bop_patterns)

    def test_geometry_snapping_and_hard_gates(self):
        bars = _make_bull_abc_series()
        cutoff = bars.index[68].strftime("%Y-%m-%d")
        cfg = PrefilterConfig(min_bars=50, min_avg_20d_dollar_volume_usd=1_000_000.0)
        snap = analyze_symbol_as_of("SNAP", bars, cutoff, repo_root=REPO_ROOT, config=cfg)
        assert snap is not None

        # 1. Valid long review with open air / ample obstacle space -> actionable.
        good_review = VisionReview(
            symbol="SNAP",
            as_of_date=cutoff,
            label_source="ai_visual_review",
            reviewer_id="test_ai_v1",
            chart_sha256="a" * 64,
            market_cycle="strong_bull_trend",
            direction="long",
            primary_pattern="ABC_CONT",
            internal_label="H1",
            order_branch="stop_confirmation",
            a_leg_quality="strong",
            b_leg_class="controlled",
            signal_bar_offset=0,
            confidence=0.82,
            visual_evidence="Strong bull A-leg followed by tight 3-bar pullback holding EMA20.",
            competing_hypothesis="Could stall at prior swing high and form a double top.",
            invalidation_condition="Close below pullback low invalidates setup.",
        )
        geom = snap_trade_geometry(bars, snap, good_review)
        self.assertIsNotNone(geom)
        assert geom is not None
        self.assertGreater(geom.entry_trigger or 0.0, float(bars.iloc[68]["High"]))
        self.assertLess(geom.structural_stop, geom.entry_reference)
        self.assertGreaterEqual(geom.pre_entry_space_R, 1.0)

        # 2. Obstacle immediately above entry (< 1R) -> downgraded to valid_no_trade.
        tight_obstacle_review = VisionReview(
            **{
                **good_review.to_dict(),
                "obstacle_zone_hint": round(geom.entry_reference + 0.4 * geom.risk_per_unit, 4),
            }
        )
        selected, all_eval = select_candidates(
            {"SNAP": bars},
            {"SNAP": snap},
            [tight_obstacle_review],
            config=SelectionConfig(min_space_r=1.0),
        )
        self.assertEqual(len(selected), 0)
        self.assertEqual(all_eval[0].decision, "valid_no_trade")
        self.assertTrue(any("insufficient_space" in r for r in all_eval[0].decision_reasons))

        # 3. Bearish L1 against rising EMA20/50 -> downgraded to observation_only by H/L EMA gate.
        counter_ema_review = VisionReview(
            **{
                **good_review.to_dict(),
                "direction": "short",
                "internal_label": "L1",
            }
        )
        sel_hl, eval_hl = select_candidates(
            {"SNAP": bars},
            {"SNAP": snap},
            [counter_ema_review],
            config=SelectionConfig(enforce_hl_ema_gate=True),
        )
        self.assertEqual(len(sel_hl), 0)
        self.assertEqual(eval_hl[0].decision, "observation_only")
        self.assertEqual(eval_hl[0].h_l_ema_slope_gate, "fail_flat_or_opposite")

    def test_vision_review_validation_blocks_spoofing_and_hallucinations(self):
        bars = _make_bull_abc_series()
        cutoff = bars.index[68].strftime("%Y-%m-%d")

        spoofed = VisionReview(
            symbol="BAD",
            as_of_date=cutoff,
            label_source="human_chart_review",
            reviewer_id="ai_pretender",
            chart_sha256="b" * 64,
            market_cycle="strong_bull_trend",
            direction="long",
            primary_pattern="ABC_CONT",
            visual_evidence="test",
            competing_hypothesis="test",
            invalidation_condition="test",
        )
        errs = validate_vision_review(spoofed, expected_chart_sha256="a" * 64, symbol_bars=bars.iloc[:69])
        self.assertTrue(any("human_chart_review" in e for e in errs))
        self.assertTrue(any("chart_sha256 mismatch" in e for e in errs))

        hallucinated = VisionReview(
            symbol="BAD",
            as_of_date=cutoff,
            label_source="ai_visual_review",
            reviewer_id="vision_v1",
            chart_sha256="a" * 64,
            market_cycle="strong_bull_trend",
            direction="long",
            primary_pattern="ABC_CONT",
            stop_zone_hint=99999.0,
            visual_evidence="test",
            competing_hypothesis="test",
            invalidation_condition="test",
        )
        errs_h = validate_vision_review(hallucinated, expected_chart_sha256="a" * 64, symbol_bars=bars.iloc[:69])
        self.assertTrue(any("wildly outside" in e for e in errs_h))

    def test_earnings_three_session_helper(self):
        self.assertEqual(compute_earnings_within_3_sessions("2025-05-05", "2025-05-08"), "yes")
        self.assertEqual(compute_earnings_within_3_sessions("2025-05-05", "2025-05-12"), "no")
        self.assertEqual(compute_earnings_within_3_sessions("2025-05-05", None), "unknown")

    def test_ai_replay_adapter_semantics_and_provenance(self):
        # Reject human_chart_review in AI replay adapter
        bad_contract = AiReplayContract(
            sample_id="BAD-1",
            symbol="SYM",
            decision_date="2025-01-03",
            direction="long",
            primary_pattern="ABC_CONT",
            internal_label="H1",
            market_cycle="strong_bull_trend",
            order_branch="stop_confirmation",
            entry_trigger=101.0,
            structural_stop=98.0,
            first_obstacle=104.5,
            target_price=107.0,
            max_hold_bars=5,
            gap_policy="skip",
            label_source="human_chart_review",
            reviewer_id="spoof",
            daily_context_window=">=2y",
            event_context="ordinary_non_event",
            lineage_id="SYM:1",
        )
        with self.assertRaises(AiReplayValidationError):
            validate_ai_contract(bad_contract)

        # Build controlled price path:
        # Bar 0 (2025-01-02): prior bar
        # Bar 1 (2025-01-03): decision date
        # Bar 2 (2025-01-06): triggers stop at 101.0 (Open=100.5, High=102.0, Low=100.0, Close=101.8)
        # Bar 3 (2025-01-07): hits target 107.0 cleanly -> WIN (+2R)
        dates = pd.bdate_range("2025-01-02", periods=6)
        win_df = pd.DataFrame(
            {
                "Open": [99.0, 100.0, 100.5, 102.0, 106.0, 106.5],
                "High": [100.0, 100.8, 102.0, 107.5, 108.0, 108.0],
                "Low": [98.5, 99.0, 100.0, 101.5, 105.0, 105.5],
                "Close": [99.5, 100.5, 101.8, 107.0, 107.2, 107.0],
                "Volume": [1_000_000.0] * 6,
            },
            index=dates,
        )
        win_contract = AiReplayContract(
            **{**bad_contract.to_dict(), "sample_id": "AI-WIN", "label_source": "ai_visual_review"}
        )
        res_win = replay_ai_contract(win_contract, win_df)
        self.assertEqual(res_win["fill_status"], "filled")
        self.assertEqual(res_win["trade_result"], "win")
        self.assertAlmostEqual(res_win["realized_R"], 2.0, places=3)
        self.assertEqual(res_win["first_obstacle_hit"], "yes")

        # Same-bar SL & TP hit -> excluded as ambiguous_intrabar
        ambig_df = win_df.copy()
        ambig_df.iloc[3, ambig_df.columns.get_loc("Low")] = 97.0
        ambig_df.iloc[3, ambig_df.columns.get_loc("High")] = 108.0
        res_ambig = replay_ai_contract(win_contract, ambig_df)
        self.assertEqual(res_ambig["ambiguous_intrabar"], "yes")
        self.assertEqual(res_ambig["evidence_status"], "excluded_ambiguous")
        self.assertIsNone(res_ambig["realized_R"])

        # Opening gap above stop trigger with gap_policy='skip' -> opening-skip
        gap_df = win_df.copy()
        gap_df.iloc[2, gap_df.columns.get_loc("Open")] = 103.0
        gap_df.iloc[2, gap_df.columns.get_loc("High")] = 104.0
        gap_df.iloc[2, gap_df.columns.get_loc("Low")] = 102.5
        res_gap = replay_ai_contract(win_contract, gap_df)
        self.assertEqual(res_gap["fill_status"], "opening-skip")

        summary = build_ai_replay_summary([res_win, res_ambig, res_gap])
        self.assertEqual(summary["overall"]["completed_comparable_count"], 1)
        self.assertEqual(summary["overall"]["ambiguous_excluded_count"], 1)
        self.assertEqual(summary["overall"]["opening_skip_count"], 1)
        self.assertEqual(summary["overall"]["win_rate_pct"], 100.0)

    def test_end_to_end_cli_on_real_repo_fixture(self):
        if not REAL_PRICES_CSV.is_file():
            self.skipTest("real fixture CSV not present")
        universe = load_ohlcv_universe(REAL_PRICES_CSV)
        # Pick a historical cutoff with >= 30 future bars so replay can evaluate real outcomes.
        sample_sym = sorted(universe.keys())[0]
        cutoff = universe[sample_sym].index[-40].strftime("%Y-%m-%d")

        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "run_out"
            rc = pa_screener.main(
                [
                    "run",
                    "--prices",
                    str(REAL_PRICES_CSV),
                    "--as-of-date",
                    cutoff,
                    "--output-dir",
                    str(out_dir),
                    "--min-dollar-volume",
                    "0",
                    "--reviewer",
                    "heuristic",
                    "--top-k",
                    "5",
                    "--with-replay",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "vision_packet.json").is_file())
            self.assertTrue((out_dir / "vision_reviews.json").is_file())
            self.assertTrue((out_dir / "candidates.json").is_file())
            self.assertTrue((out_dir / "selection_report.md").is_file())
            self.assertTrue((out_dir / "ai_replay_contracts.csv").is_file())
            self.assertTrue((out_dir / "replay" / "ai_replay_results.csv").is_file())
            self.assertTrue((out_dir / "replay" / "ai_replay_summary.json").is_file())

            cand_payload = json.loads((out_dir / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(cand_payload["as_of_date"], cutoff)
            self.assertGreater(cand_payload["summary_counts"]["total_evaluated"], 0)

    def test_external_vision_cli_hook_offline(self):
        bars = _make_bull_abc_series()
        cutoff = bars.index[68].strftime("%Y-%m-%d")
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            price_csv = tmp_path / "ABCX.csv"
            bars.reset_index(names="Date").assign(Symbol="ABCX").to_csv(price_csv, index=False)

            # Tiny offline external script that reads PA_VISION_PACKET and emits a valid ai_visual_review.
            ext_script = tmp_path / "mock_vision.py"
            ext_script.write_text(
                (
                    "import json, os, pathlib\n"
                    "pkt = json.loads(pathlib.Path(os.environ['PA_VISION_PACKET']).read_text(encoding='utf-8'))\n"
                    "reviews = []\n"
                    "for it in pkt['items']:\n"
                    "    reviews.append({\n"
                    "        'symbol': it['symbol'], 'as_of_date': it['as_of_date'],\n"
                    "        'label_source': 'external_vision_cli', 'reviewer_id': 'mock_vlm',\n"
                    "        'chart_sha256': it['chart_sha256'], 'market_cycle': 'strong_bull_trend',\n"
                    "        'direction': 'long', 'primary_pattern': 'ABC_CONT', 'internal_label': 'H1',\n"
                    "        'order_branch': 'stop_confirmation', 'signal_bar_offset': 0, 'confidence': 0.85,\n"
                    "        'visual_evidence': 'Clean bull trend pullback.',\n"
                    "        'competing_hypothesis': 'Could stall at high.',\n"
                    "        'invalidation_condition': 'Break below pullback low.'\n"
                    "    })\n"
                    "pathlib.Path(os.environ['PA_VISION_OUTPUT']).write_text("
                    "json.dumps({'reviews': reviews}), encoding='utf-8')\n"
                ),
                encoding="utf-8",
            )
            out_dir = tmp_path / "ext_out"
            cmd = f'"{sys.executable}" "{ext_script}"'
            rc = pa_screener.main(
                [
                    "run",
                    "--prices",
                    str(price_csv),
                    "--as-of-date",
                    cutoff,
                    "--output-dir",
                    str(out_dir),
                    "--min-bars",
                    "50",
                    "--min-dollar-volume",
                    "0",
                    "--reviewer",
                    "external",
                    "--vision-cmd",
                    cmd,
                    "--no-charts",
                ]
            )
            self.assertEqual(rc, 0)
            cand_payload = json.loads((out_dir / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(cand_payload["summary_counts"]["actionable"], 1)
            self.assertEqual(cand_payload["selected"][0]["review"]["label_source"], "external_vision_cli")

    def test_csv_free_online_tradingview_web_pipeline(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. web-init generates TradingView URLs & capture plan with zero CSV.
            rc_init = pa_screener.main(
                [
                    "web-init",
                    "--symbols",
                    "NVDA,AAPL,TSLA",
                    "--site",
                    "tradingview",
                    "--as-of-date",
                    "2026-12-28",
                    "--output-dir",
                    str(tmp_path),
                ]
            )
            self.assertEqual(rc_init, 0)
            plan = json.loads((tmp_path / "web_capture_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["mode"], "online_web_chart_no_csv")
            self.assertEqual(plan["target_count"], 3)
            self.assertIn("tradingview.com/chart/?symbol=NVDA", plan["targets"][0]["chart_url"])

            # Create dummy captured screenshot files to verify SHA-256 auto-hashing.
            shot_nvda = tmp_path / "nvda_daily.png"
            shot_aapl = tmp_path / "aapl_daily.png"
            shot_nvda.write_bytes(b"\x89PNG\r\n\x1a\nnvda-mock")
            shot_aapl.write_bytes(b"\x89PNG\r\n\x1a\naapl-mock")

            # 2. web-select evaluates online reviews without any CSV.
            reviews_payload = {
                "reviews": [
                    {
                        "symbol": "NVDA",
                        "as_of_date": "2026-12-28",
                        "source_site": "tradingview",
                        "chart_url": "https://www.tradingview.com/chart/?symbol=NASDAQ:NVDA",
                        "captured_at": "2026-12-28T14:05:00+08:00",
                        "label_source": "ai_visual_review",
                        "reviewer_id": "antigravity_browser_v1",
                        "chart_image_paths": [str(shot_nvda)],
                        "daily_context_window": ">=2y",
                        "ema20_slope": "up",
                        "ema50_slope": "up",
                        "avg_20d_dollar_volume_usd": 25_000_000_000.0,
                        "earnings_within_3_sessions": "no",
                        "market_cycle": "strong_bull_trend",
                        "direction": "long",
                        "primary_pattern": "ABC_CONT",
                        "internal_label": "H2",
                        "order_branch": "stop_confirmation",
                        "a_leg_quality": "strong",
                        "b_leg_class": "controlled",
                        "price_precision": "ohlc_legend_exact",
                        "entry_price": 142.50,
                        "structural_stop": 136.00,
                        "first_obstacle": 152.00,
                        "first_obstacle_label": "prior_swing_high",
                        "meta_components": ["rising_ema20", "prior_breakout_level"],
                        "confidence": 0.84,
                        "visual_evidence": "Strong bull impulse followed by 2-legged pullback holding EMA20.",
                        "competing_hypothesis": "Could form double top near 152 if follow-through stalls.",
                        "invalidation_condition": "Daily close below 136.00 breaks bull pullback structure.",
                    },
                    {
                        "symbol": "AAPL",
                        "as_of_date": "2026-12-28",
                        "source_site": "tradingview",
                        "chart_url": "https://www.tradingview.com/chart/?symbol=NASDAQ:AAPL",
                        "captured_at": "2026-12-28T14:06:00+08:00",
                        "label_source": "ai_visual_review",
                        "reviewer_id": "antigravity_browser_v1",
                        "chart_image_paths": [str(shot_aapl)],
                        "daily_context_window": ">=2y",
                        "ema20_slope": "up",
                        "ema50_slope": "up",
                        "earnings_within_3_sessions": "no",
                        "market_cycle": "broad_bull_channel",
                        "direction": "long",
                        "primary_pattern": "BOP",
                        "internal_label": "none",
                        "order_branch": "stop_confirmation",
                        "price_precision": "axis_zone_estimate",
                        "entry_price": 250.0,
                        "structural_stop": 240.0,
                        "first_obstacle": 255.0,
                        "first_obstacle_label": "channel_top",
                        "confidence": 0.72,
                        "visual_evidence": "Breakout pullback near prior resistance, but channel top is close.",
                        "competing_hypothesis": "Insufficient space to upper channel line (< 1R).",
                        "invalidation_condition": "Drop back below 240 invalidates breakout acceptance.",
                    },
                ]
            }
            reviews_path = tmp_path / "web_reviews.json"
            reviews_path.write_text(json.dumps(reviews_payload), encoding="utf-8")

            rc_sel = pa_screener.main(
                [
                    "web-select",
                    "--reviews",
                    str(reviews_path),
                    "--output-dir",
                    str(tmp_path / "web_out"),
                ]
            )
            self.assertEqual(rc_sel, 0)
            out_json = json.loads((tmp_path / "web_out" / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(out_json["summary_counts"]["actionable"], 1)
            self.assertEqual(out_json["summary_counts"]["valid_no_trade"], 1)
            self.assertEqual(out_json["selected"][0]["symbol"], "NVDA")
            self.assertEqual(len(out_json["selected"][0]["review"]["chart_sha256"]), 64)
            report_text = (tmp_path / "web_out" / "selection_report.md").read_text(encoding="utf-8")
            self.assertIn("tradingview.com/chart/?symbol=NASDAQ:NVDA", report_text)

    def test_read_only_market_fetch_parsers_and_universe(self):
        self.assertGreaterEqual(len(DEFAULT_US_LIQUID_UNIVERSE), 100)
        self.assertEqual(load_universe_symbols(symbols=["aapl", "NVDA", "AAPL"]), ["AAPL", "NVDA"])

        yahoo_payload = {
            "chart": {
                "error": None,
                "result": [
                    {
                        "timestamp": [1735776000, 1735862400],
                        "indicators": {
                            "quote": [
                                {
                                    "open": [100.0, 101.0],
                                    "high": [102.0, 103.5],
                                    "low": [99.5, 100.5],
                                    "close": [101.2, 103.0],
                                    "volume": [1200000, 1500000],
                                }
                            ]
                        },
                    }
                ],
            }
        }
        y_df = parse_yahoo_chart_json(yahoo_payload, "TEST")
        self.assertEqual(len(y_df), 2)
        self.assertAlmostEqual(float(y_df["Close"].iloc[-1]), 103.0)

        stooq_text = (
            "Date,Open,High,Low,Close,Volume\n"
            "2025-01-02,50.0,51.5,49.5,51.0,900000\n"
            "2025-01-03,51.2,52.0,50.8,51.8,950000\n"
        )
        s_df = parse_stooq_csv(stooq_text, "TEST")
        self.assertEqual(len(s_df), 2)
        self.assertAlmostEqual(float(s_df["High"].iloc[-1]), 52.0)

        # Stooq JS verification HTML page raises clear error instead of silent empty parse
        with self.assertRaisesRegex(ValueError, "browser-verification"):
            parse_stooq_csv("<!DOCTYPE html><html><body>Enable JavaScript</body></html>", "TEST")

        # Futu code normalization and kline parsing
        self.assertEqual(normalize_futu_code("aapl"), "US.AAPL")
        self.assertEqual(normalize_futu_code("HK.00700"), "HK.00700")
        self.assertEqual(strip_market_prefix("US.COHR"), "COHR")
        futu_raw = pd.DataFrame(
            {
                "code": ["US.COHR", "US.COHR"],
                "time_key": ["2026-12-23 00:00:00", "2026-12-24 00:00:00"],
                "open": [255.0, 257.05],
                "high": [263.0, 262.27],
                "low": [254.0, 254.06],
                "close": [261.73, 257.40],
                "volume": [3100000, 2890000],
            }
        )
        f_df = parse_futu_kline_df(futu_raw, "COHR")
        self.assertEqual(len(f_df), 2)
        self.assertAlmostEqual(float(f_df["Close"].iloc[-1]), 257.40)

        # Futu WebAPI REST JSON parsing (with pagination and error handling)
        webapi_payload = {
            "code": 0,
            "msg": "",
            "data": {
                "kline_list": [
                    {
                        "time_key": 1798070400000,
                        "date": 20261224,
                        "time_zone": -5,
                        "open": 55.67,
                        "high": 58.08,
                        "low": 54.90,
                        "close": 57.05,
                        "volume": 27060000,
                    }
                ],
                "pagination": {"has_more": True, "next_page_token": "tok_abc"},
            },
        }
        w_df, next_tok = parse_futu_webapi_kline_json(webapi_payload, "CRWV")
        self.assertEqual(len(w_df), 1)
        self.assertAlmostEqual(float(w_df["Close"].iloc[-1]), 57.05)
        self.assertEqual(next_tok, "tok_abc")
        with self.assertRaisesRegex(ValueError, "code=-12006"):
            parse_futu_webapi_kline_json({"code": -12006, "msg": "unauthorized"}, "CRWV")

        # Futu WebAPI AppKey + Ed25519 & RSA-SHA256 signing headers (no Bearer prefix)
        from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            NoEncryption,
            PrivateFormat,
        )

        ed_key = ed25519.Ed25519PrivateKey.generate()
        ed_pem = ed_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        ed_headers = _build_futu_webapi_headers(
            method="GET",
            path="/api/v1.0/quote/US.NVDA/history-kline",
            query_string="ktype=2&num=5",
            app_key="app_test_123",
            private_key_pem=ed_pem,
        )
        self.assertEqual(ed_headers["X-Api-Key"], "app_test_123")
        self.assertIn("X-Timestamp", ed_headers)
        self.assertIn("X-Nonce", ed_headers)
        self.assertFalse(ed_headers["Authorization"].startswith("Bearer "))

        rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        rsa_pem = rsa_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        rsa_headers = _build_futu_webapi_headers(
            method="GET",
            path="/api/v1.0/quote/US.NVDA/history-kline",
            query_string="ktype=2&num=5",
            app_key="app_test_rsa",
            private_key_pem=rsa_pem,
        )
        self.assertEqual(rsa_headers["X-Api-Key"], "app_test_rsa")
        self.assertGreater(len(rsa_headers["Authorization"]), 100)

        # Futu OAuth 2.1 + PKCE challenge & authorize URL format
        challenge = compute_pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        self.assertEqual(challenge, "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
        auth_url = build_authorize_url(
            client_id="cid-123",
            code_challenge=challenge,
            redirect_uri="http://localhost:60355/callback",
            state="st-xyz",
        )
        self.assertIn("/oauth2/authorize/confirm?", auth_url)
        self.assertIn("code_challenge_method=S256", auth_url)

    def test_p0_expanded_universe_and_tradingview_watchlist_import(self):
        self.assertGreaterEqual(len(EXPANDED_US_LIQUID_UNIVERSE), 300)
        self.assertEqual(len(EXPANDED_US_LIQUID_UNIVERSE), len(set(EXPANDED_US_LIQUID_UNIVERSE)))
        self.assertEqual(get_symbol_sector("NVDA"), ("Semiconductors", "SMH"))
        self.assertEqual(get_symbol_sector("VRT"), ("Industrials", "XLI"))
        self.assertEqual(get_symbol_sector("NONEXISTENT_XYZ"), ("unknown", ""))

        self.assertEqual(normalize_watchlist_token("NASDAQ:NVDA"), "NVDA")
        self.assertEqual(normalize_watchlist_token("NYSE:VRT"), "VRT")
        self.assertEqual(normalize_watchlist_token("US.AAPL"), "AAPL")
        self.assertEqual(normalize_watchlist_token("Symbol"), "")

        with TemporaryDirectory() as tmp:
            wl = Path(tmp) / "tv_watchlist.txt"
            wl.write_text("NASDAQ:NVDA, NYSE:VRT, AMEX:SPY, NASDAQ:NVDA\n# comment\nUS.COHR\n", encoding="utf-8")
            syms = load_universe_symbols(universe_file=wl, include_benchmarks=True)
            self.assertEqual(syms[:4], ["NVDA", "VRT", "SPY", "COHR"])
            for etf in ALL_CONTEXT_ETFS:
                self.assertIn(etf, syms)

    def test_p0_sqlite_cache_zero_lookahead_and_earnings_gate(self):
        closes = [100.0 + i * 0.4 for i in range(120)]
        bars = _make_bars(closes, start="2025-01-02")
        cutoff = pd.Timestamp(bars.index[79]).strftime("%Y-%m-%d")

        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "cache.sqlite"
            written1 = upsert_universe_bars(db, {"NVDA": bars.iloc[:80]}, default_source="seed")
            self.assertEqual(written1["symbols_written"], 1)
            self.assertEqual(written1["rows_upserted"], 80)

            # Incremental overlap upsert deduplicates cleanly without duplicating rows.
            written2 = upsert_universe_bars(db, {"NVDA": bars.iloc[75:]}, default_source="delta")
            self.assertEqual(written2["rows_upserted"], 45)
            stats = get_cache_stats(db)
            self.assertEqual(stats["symbol_count"], 1)
            self.assertEqual(stats["bar_count"], 120)
            latest = get_latest_bar_dates(db, ["NVDA"])
            self.assertEqual(latest["NVDA"], pd.Timestamp(bars.index[-1]).strftime("%Y-%m-%d"))

            # Strict zero-lookahead query <= cutoff excludes bars 80..119.
            loaded = load_universe_from_cache(db, symbols=["NVDA"], as_of_date=cutoff)
            self.assertEqual(len(loaded["NVDA"]), 80)
            self.assertEqual(pd.Timestamp(loaded["NVDA"].index[-1]).strftime("%Y-%m-%d"), cutoff)

            # Earnings metadata upsert + 3-session gate evaluation.
            next_day = (pd.Timestamp(cutoff) + pd.Timedelta(days=2)).strftime("%Y-%m-%d")
            far_day = (pd.Timestamp(cutoff) + pd.Timedelta(days=20)).strftime("%Y-%m-%d")
            count = upsert_earnings_dates(
                db,
                {"NVDA": next_day, "VRT": far_day},
                sector_map=SYMBOL_SECTOR_MAP,
            )
            self.assertEqual(count, 2)
            meta = load_cached_metadata(db, as_of_date=cutoff)
            self.assertEqual(meta["NVDA"].earnings_within_3_sessions, "yes")
            self.assertEqual(meta["NVDA"].sector, "Semiconductors")
            self.assertEqual(meta["VRT"].earnings_within_3_sessions, "no")

    def test_p0_causal_market_and_sector_context_zero_lookahead(self):
        bull_closes = [100.0 + i * 0.6 for i in range(90)]
        bear_closes = [160.0 - i * 0.5 for i in range(90)]
        spy_bars = _make_bars(bull_closes, start="2025-01-02")
        qqq_bars = _make_bars(bull_closes, start="2025-01-02")
        iwm_bars = _make_bars(bull_closes, start="2025-01-02")
        smh_bars = _make_bars(bull_closes, start="2025-01-02")
        xle_bars = _make_bars(bear_closes, start="2025-01-02")

        cutoff = pd.Timestamp(spy_bars.index[69]).strftime("%Y-%m-%d")
        univ_a = {"SPY": spy_bars, "QQQ": qqq_bars, "IWM": iwm_bars, "SMH": smh_bars, "XLE": xle_bars}
        ctx_a = compute_market_and_sector_regimes(univ_a, cutoff)
        self.assertEqual(ctx_a["overall_market_bias"], "bullish")
        self.assertEqual(ctx_a["permission"], "long_preferred")
        self.assertEqual(ctx_a["sectors"]["SMH"]["directional_bias"], "bullish")
        self.assertEqual(ctx_a["sectors"]["XLE"]["directional_bias"], "bearish")
        self.assertEqual(alignment_for_direction("bullish", "long"), "aligned")
        self.assertEqual(alignment_for_direction("bullish", "short"), "counter")

        # Mutate bars strictly AFTER cutoff to crash -80%; causal regimes must stay bit-identical.
        spy_mut = spy_bars.copy()
        smh_mut = smh_bars.copy()
        for df in (spy_mut, smh_mut):
            df.iloc[70:, df.columns.get_indexer(["Open", "High", "Low", "Close"])] *= 0.2
        ctx_b = compute_market_and_sector_regimes(
            {"SPY": spy_mut, "QQQ": qqq_bars, "IWM": iwm_bars, "SMH": smh_mut, "XLE": xle_bars},
            cutoff,
        )
        self.assertEqual(ctx_a["benchmarks"], ctx_b["benchmarks"])
        self.assertEqual(ctx_a["sectors"], ctx_b["sectors"])

        enriched = enrich_metadata_with_context(["NVDA", "XOM"], {}, ctx_a)
        self.assertEqual(enriched["NVDA"].sector, "Semiconductors")
        self.assertEqual(enriched["NVDA"].sector_state, "bullish")
        self.assertEqual(enriched["NVDA"].market_state, "bullish")
        self.assertEqual(enriched["XOM"].sector, "Energy")
        self.assertEqual(enriched["XOM"].sector_state, "bearish")

    def test_p0_tiingo_polygon_and_nasdaq_earnings_parsers(self):
        tiingo_payload = [
            {
                "date": "2026-12-24T00:00:00+00:00",
                "open": 100.0,
                "high": 104.0,
                "low": 99.0,
                "close": 103.5,
                "volume": 5000000,
                "adjOpen": 50.0,
                "adjHigh": 52.0,
                "adjLow": 49.5,
                "adjClose": 51.75,
                "adjVolume": 10000000,
            }
        ]
        t_df = parse_tiingo_json(tiingo_payload, "NVDA")
        self.assertEqual(len(t_df), 1)
        self.assertAlmostEqual(float(t_df["Close"].iloc[-1]), 51.75)
        self.assertAlmostEqual(float(t_df["Volume"].iloc[-1]), 10_000_000.0)

        polygon_payload = {
            "status": "OK",
            "results": [
                {"t": 1735776000000, "o": 200.0, "h": 205.0, "l": 198.0, "c": 204.2, "v": 3200000},
                {"t": 1735862400000, "o": 204.0, "h": 208.0, "l": 202.5, "c": 207.5, "v": 4100000},
            ],
        }
        p_df = parse_polygon_aggs_json(polygon_payload, "AAPL")
        self.assertEqual(len(p_df), 2)
        self.assertAlmostEqual(float(p_df["Close"].iloc[-1]), 207.5)

        nasdaq_payload = {
            "data": {
                "rows": [
                    {"symbol": "nvda", "name": "NVIDIA Corp"},
                    {"symbol": "VRT", "name": "Vertiv Holdings"},
                    {"symbol": "", "name": "Blank"},
                ]
            }
        }
        earn = parse_nasdaq_earnings_json(nasdaq_payload, "2026-12-31")
        self.assertEqual(earn, {"NVDA": "2026-12-31", "VRT": "2026-12-31"})

    def test_p0_cli_cache_sync_market_context_and_cache_scan_offline(self):
        bull_closes = [100.0 + i * 0.55 for i in range(95)]
        # Build a clean pullback on NVDA for the final 5 bars to trigger Stage 1 hints
        nvda_closes = [100.0 + i * 0.7 for i in range(88)] + [159.0, 157.5, 156.2, 157.0, 158.8, 157.8, 160.2]
        spy_df = _make_bars(bull_closes, start="2025-01-02", volume=50_000_000.0)
        qqq_df = _make_bars(bull_closes, start="2025-01-02", volume=40_000_000.0)
        smh_df = _make_bars(bull_closes, start="2025-01-02", volume=10_000_000.0)
        nvda_df = _make_bars(nvda_closes, start="2025-01-02", volume=15_000_000.0)
        cutoff = pd.Timestamp(nvda_df.index[-1]).strftime("%Y-%m-%d")

        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            seed_csv = tmp_path / "seed_prices.csv"
            frames = []
            for sym, df in [("SPY", spy_df), ("QQQ", qqq_df), ("SMH", smh_df), ("NVDA", nvda_df)]:
                copy = df.copy()
                copy.insert(0, "Date", pd.to_datetime(copy.index).strftime("%Y-%m-%d"))
                copy["Symbol"] = sym
                frames.append(copy[["Symbol", "Date", "Open", "High", "Low", "Close", "Volume"]])
            pd.concat(frames, ignore_index=True).to_csv(seed_csv, index=False)

            db_path = tmp_path / "test_cache.sqlite"
            rc_sync = pa_screener.main(
                ["cache-sync", "--cache-db", str(db_path), "--import-csv", str(seed_csv)]
            )
            self.assertEqual(rc_sync, 0)

            ctx_out = tmp_path / "ctx_only.json"
            rc_ctx = pa_screener.main(
                [
                    "market-context",
                    "--cache-db",
                    str(db_path),
                    "--as-of-date",
                    cutoff,
                    "--output",
                    str(ctx_out),
                ]
            )
            self.assertEqual(rc_ctx, 0)
            ctx_data = json.loads(ctx_out.read_text(encoding="utf-8"))
            self.assertEqual(ctx_data["overall_market_bias"], "bullish")
            self.assertIn("SMH", ctx_data["sectors"])

            scan_dir = tmp_path / "scan_out"
            rc_scan = pa_screener.main(
                [
                    "cache-scan",
                    "--cache-db",
                    str(db_path),
                    "--as-of-date",
                    cutoff,
                    "--output-dir",
                    str(scan_dir),
                    "--include-no-hint",
                    "--no-charts",
                ]
            )
            self.assertEqual(rc_scan, 0)
            self.assertTrue((scan_dir / "market_context.json").is_file())
            plan = json.loads((scan_dir / "web_capture_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["market_context"]["overall_market_bias"], "bullish")
            # Non-ETF equity NVDA should be scanned, while benchmark ETFs SPY/QQQ/SMH are used as context only.
            target_syms = [t["symbol"] for t in plan["targets"]]
            self.assertEqual(target_syms, ["NVDA"])
            self.assertEqual(plan["targets"][0]["sector"], "Semiconductors")
            self.assertEqual(plan["targets"][0]["sector_state"], "bullish")
            self.assertEqual(plan["targets"][0]["market_state"], "bullish")

    def test_p1_weekly_resampling_and_mtf_zero_lookahead(self):
        # 120 business days (~24 weeks) of steady bull trend.
        closes = [100.0 + i * 0.55 for i in range(120)]
        bars = _make_bars(closes, start="2025-01-02", volume=5_000_000.0)
        # Pick a Tuesday/Wednesday cutoff near bar 95 so the current week is mid-week partial.
        cutoff_idx = next(i for i in range(88, 100) if pd.Timestamp(bars.index[i]).weekday() == 1)
        cutoff = pd.Timestamp(bars.index[cutoff_idx]).strftime("%Y-%m-%d")

        weekly_a, is_partial_a = resample_daily_to_weekly_causal(bars, cutoff)
        self.assertTrue(is_partial_a)
        self.assertEqual(pd.Timestamp(weekly_a.index[-1]).strftime("%Y-%m-%d"), cutoff)
        ctx_a = analyze_weekly_context(bars, cutoff, daily_atr14=1.5)
        self.assertIsNotNone(ctx_a)
        assert ctx_a is not None
        self.assertEqual(ctx_a.weekly_bias, "bullish")
        self.assertEqual(ctx_a.week_end_date, cutoff)
        self.assertEqual(evaluate_mtf_alignment(ctx_a, "long"), ("aligned", 0.05))
        self.assertEqual(evaluate_mtf_alignment(ctx_a, "short"), ("counter", -0.04))

        # Mutate the rest of the SAME week (Wed/Thu/Fri) and later weeks by -90%: zero lookahead!
        bars_mut = bars.copy()
        bars_mut.iloc[cutoff_idx + 1 :, bars_mut.columns.get_indexer(["Open", "High", "Low", "Close"])] *= 0.1
        ctx_b = analyze_weekly_context(bars_mut, cutoff, daily_atr14=1.5)
        self.assertEqual(ctx_a, ctx_b)

        with TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "w1.png"
            p2 = Path(tmp) / "w2.png"
            sha1 = render_review_chart("TEST", bars, cutoff, p1, include_weekly_panel=True)
            sha2 = render_review_chart("TEST", bars_mut, cutoff, p2, include_weekly_panel=True)
            self.assertEqual(sha1, sha2)
            self.assertGreater(p1.stat().st_size, 10_000)

    def test_p1_all_phase2_detectors_registered_and_trigger(self):
        # All 14 registered pattern codes (covering all 16 pattern families) have active specs.
        spec_codes = {s.code for s in PATTERN_SPECS}
        self.assertEqual(set(ALL_ACTIVE_PATTERNS), spec_codes)
        for spec in PATTERN_SPECS:
            if spec.code != "RANGE_EDGE":
                self.assertIsNotNone(spec.detector, f"{spec.code} missing detector")

        def _make_ohlc(rows: list[tuple[float, float, float, float, float]]) -> pd.DataFrame:
            idx = pd.bdate_range("2025-01-02", periods=len(rows))
            return pd.DataFrame(rows, index=idx, columns=["Open", "High", "Low", "Close", "Volume"])

        # 1. Bullish MTR + Double Bottom: downtrend -> low at 80 -> rally above EMA20 to 92 -> retest 81 + bull bar
        mtr_closes = (
            [110.0 - i * 0.9 for i in range(32)]  # drops ~110 -> 82.1
            + [81.0, 80.0, 81.2, 83.0, 85.5, 88.0, 90.5, 92.5, 91.8, 90.0, 87.5, 85.0, 83.0, 81.5, 80.8, 83.2]
        )
        mtr_df = _make_bars(mtr_closes, start="2025-01-02", spread=0.7, volume=4_000_000.0)
        mtr_df.iloc[-1, mtr_df.columns.get_loc("Open")] = 80.9
        mtr_df.iloc[-1, mtr_df.columns.get_loc("Low")] = 80.5
        mtr_df.iloc[-1, mtr_df.columns.get_loc("Close")] = 83.5
        mtr_df.iloc[-1, mtr_df.columns.get_loc("High")] = 83.9
        mtr_snap = analyze_symbol_as_of(
            "MTR_TEST", mtr_df, mtr_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=40, max_phase=2)
        )
        assert mtr_snap is not None
        mtr_codes = {(h.pattern, h.direction) for h in mtr_snap.pattern_hints}
        self.assertIn(("MTR", "long"), mtr_codes)
        self.assertIn(("DOUBLE_TOP_BOTTOM", "long"), mtr_codes)

        # Verify max_phase=1 excludes Phase 2 hints
        mtr_p1 = analyze_symbol_as_of(
            "MTR_TEST", mtr_df, mtr_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=40, max_phase=1)
        )
        assert mtr_p1 is not None
        self.assertTrue(all(h.pattern in PHASE1_ACTIVE_PATTERNS for h in mtr_p1.pattern_hints))

        # 2. Minervini VCP: Stage-2 bull uptrend + T1 (16%) -> T2 (8%) -> T3 (3%) + volume dry-up
        vcp_rows: list[tuple[float, float, float, float, float]] = []
        # 40 bars steady uptrend 100 -> 140
        for i in range(40):
            c = 100.0 + i * 1.0
            vcp_rows.append((c - 0.5, c + 1.0, c - 1.0, c, 3_000_000.0))
        # T1 (20 bars): wide oscillation 148 -> 126 (~15%)
        t1_vals = [145, 148, 144, 138, 132, 128, 126, 129, 133, 137, 141, 144, 146, 143, 139, 135, 133, 136, 140, 143]
        for c in t1_vals:
            vcp_rows.append((c - 0.4, c + 1.0, c - 1.0, float(c), 3_200_000.0))
        # T2 (12 bars): tighter oscillation 145 -> 136 (~6.2%)
        t2_vals = [144, 145, 142, 139, 137, 136, 138, 140, 142, 144, 143, 142]
        for c in t2_vals:
            vcp_rows.append((c - 0.3, c + 0.6, c - 0.6, float(c), 2_200_000.0))
        # T3 (8 bars): very tight 143.5 -> 141.0 (~2.2%) with low volume + breakout bar at last
        t3_vals = [142.5, 143.0, 142.2, 141.8, 142.0, 142.6, 142.8, 143.1]
        for c in t3_vals:
            vcp_rows.append((c - 0.2, c + 0.35, c - 0.35, float(c), 1_100_000.0))
        vcp_rows.append((143.0, 145.5, 142.9, 145.2, 4_500_000.0))
        vcp_df = _make_ohlc(vcp_rows)
        vcp_snap = analyze_symbol_as_of(
            "VCP_TEST", vcp_df, vcp_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=60, max_phase=2)
        )
        assert vcp_snap is not None
        self.assertIn(("VCP", "long"), {(h.pattern, h.direction) for h in vcp_snap.pattern_hints})

        # 3. Two-Bar Reversal (2BR) & Opening Reversal at EMA20 / gap down
        base_rows = [(100.0 + i * 0.4, 100.8 + i * 0.4, 99.6 + i * 0.4, 100.3 + i * 0.4, 3_000_000.0) for i in range(45)]
        prev_c = base_rows[-1][3]
        # Strong bear bar pulling back to EMA20, then gap-down open reversed to strong bull bar
        base_rows.append((prev_c, prev_c + 0.2, prev_c - 2.6, prev_c - 2.4, 3_500_000.0))
        c_bear = base_rows[-1][3]
        base_rows.append((c_bear - 1.2, c_bear + 2.8, c_bear - 1.4, c_bear + 2.6, 4_200_000.0))
        or_df = _make_ohlc(base_rows)
        or_snap = analyze_symbol_as_of(
            "OR_TEST", or_df, or_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=40, max_phase=2)
        )
        assert or_snap is not None
        or_codes = {(h.pattern, h.direction) for h in or_snap.pattern_hints}
        self.assertIn(("INSIDE_BAR_2BR", "long"), or_codes)
        self.assertIn(("OPENING_REVERSAL", "long"), or_codes)

        # 4. Final Flag exhaustion: strong rally -> 8-bar tight horizontal flag -> upside poke failing bearish
        ff_rows = [(100.0 + i * 1.1, 100.8 + i * 1.1, 99.6 + i * 1.1, 100.5 + i * 1.1, 3_000_000.0) for i in range(36)]
        top_px = ff_rows[-1][3]
        for k in range(9):
            o = top_px + (0.2 if k % 2 == 0 else -0.2)
            c = top_px + (-0.2 if k % 2 == 0 else 0.2)
            ff_rows.append((o, top_px + 0.7, top_px - 0.7, c, 2_500_000.0))
        # Final upside poke then bearish reversal bar back into flag
        ff_rows.append((top_px + 0.4, top_px + 2.0, top_px + 0.3, top_px + 1.6, 3_200_000.0))
        ff_rows.append((top_px + 1.5, top_px + 1.8, top_px - 0.4, top_px - 0.1, 3_800_000.0))
        ff_df = _make_ohlc(ff_rows)
        ff_snap = analyze_symbol_as_of(
            "FF_TEST", ff_df, ff_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=40, max_phase=2)
        )
        assert ff_snap is not None
        self.assertIn(("FINAL_FLAG", "short"), {(h.pattern, h.direction) for h in ff_snap.pattern_hints})

        # 5. Tight Bull Channel lower-rail touch
        ch_rows = []
        for i in range(45):
            mid = 100.0 + i * 0.7 + (1.2 if (i % 6) in {1, 2} else (-1.0 if (i % 6) in {4, 5} else 0.0))
            ch_rows.append((mid - 0.3, mid + 0.8, mid - 0.8, mid + 0.3, 3_000_000.0))
        # Final bar touches lower channel rail and closes bullish
        last_mid = 100.0 + 45 * 0.7 - 1.1
        ch_rows.append((last_mid - 0.1, last_mid + 0.9, last_mid - 0.7, last_mid + 0.7, 3_100_000.0))
        ch_df = _make_ohlc(ch_rows)
        ch_snap = analyze_symbol_as_of(
            "CH_TEST", ch_df, ch_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=40, max_phase=2)
        )
        assert ch_snap is not None
        self.assertIn(("CHANNEL", "long"), {(h.pattern, h.direction) for h in ch_snap.pattern_hints})

        # 6. Contracting Triangle + Head & Shoulders Top checks
        tri_closes = (
            [100.0] * 28
            + [104, 108, 112, 110, 106, 102, 98, 101, 105, 109, 107, 104, 101, 103, 106, 107.5, 106, 103.5, 105, 108.5]
        )
        tri_df = _make_bars(tri_closes, start="2025-01-02", spread=0.45, volume=3_000_000.0)
        tri_df.iloc[-1, tri_df.columns.get_loc("Open")] = 105.5
        tri_df.iloc[-1, tri_df.columns.get_loc("Close")] = 109.2
        tri_df.iloc[-1, tri_df.columns.get_loc("High")] = 109.5
        tri_snap = analyze_symbol_as_of(
            "TRI_TEST", tri_df, tri_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=35, max_phase=2)
        )
        assert tri_snap is not None
        self.assertIn(("TRIANGLE", "long"), {(h.pattern, h.direction) for h in tri_snap.pattern_hints})

        hs_closes = (
            [100.0 + i * 0.2 for i in range(36)]
            + [110, 113, 116, 114, 111, 108, 112, 116, 121, 118, 114, 109, 107, 110, 113, 115.8, 113.0]
        )
        hs_df = _make_bars(hs_closes, start="2025-01-02", spread=0.5, volume=3_000_000.0)
        hs_df.iloc[-1, hs_df.columns.get_loc("Open")] = 115.5
        hs_df.iloc[-1, hs_df.columns.get_loc("High")] = 116.0
        hs_df.iloc[-1, hs_df.columns.get_loc("Close")] = 112.5
        hs_df.iloc[-1, hs_df.columns.get_loc("Low")] = 112.0
        hs_snap = analyze_symbol_as_of(
            "HS_TEST", hs_df, hs_df.index[-1], repo_root=REPO_ROOT, config=PrefilterConfig(min_bars=35, max_phase=2)
        )
        assert hs_snap is not None
        self.assertIn(("HEAD_SHOULDERS", "short"), {(h.pattern, h.direction) for h in hs_snap.pattern_hints})

        # Ensure Phase 2 list constant covers all 9 Phase 2 detectors.
        self.assertEqual(len(PHASE2_ACTIVE_PATTERNS), 9)

        # Verify Weekly+Daily MTF context & alignment are populated on QuantSnapshot
        self.assertIsNotNone(vcp_snap.weekly_context)
        self.assertEqual(vcp_snap.weekly_context["weekly_bias"], "bullish")
        self.assertEqual(vcp_snap.mtf_alignment, "aligned")

    def test_p2_rolling_blind_benchmark_zero_lookahead_and_cli(self):
        universe = load_ohlcv_universe(REAL_PRICES_CSV)
        cfg = BenchmarkConfig(
            step_bars=20,
            min_history_bars=80,
            min_future_bars=16,
            max_dates=8,
            max_phase=2,
            min_avg_20d_dollar_volume_usd=1_000_000.0,
            top_k_per_date=5,
            cooldown_bars=10,
        )
        out_a = run_rolling_blind_benchmark(universe, repo_root=REPO_ROOT, config=cfg)
        self.assertGreater(out_a["summary"]["benchmark_scope"]["cutoff_date_count"], 0)
        self.assertGreater(len(out_a["contracts"]), 0)
        # Strict provenance: AI/heuristic benchmark never produces human_chart_review.
        for c in out_a["contracts"]:
            self.assertNotEqual(c.label_source, "human_chart_review")

        # Strict zero-lookahead: mutating all bars strictly AFTER last cutoff date cannot alter
        # any pre-entry frozen contract!
        last_cutoff = pd.Timestamp(out_a["summary"]["benchmark_scope"]["last_cutoff_date"])
        mutated_univ = {}
        for sym, df in universe.items():
            copy = df.copy()
            mask = copy.index > last_cutoff
            if mask.any():
                copy.loc[mask, ["Open", "High", "Low", "Close"]] *= 3.0
            mutated_univ[sym] = copy
        out_b = run_rolling_blind_benchmark(mutated_univ, repo_root=REPO_ROOT, config=cfg)
        self.assertEqual(
            [c.to_dict() for c in out_a["contracts"]],
            [c.to_dict() for c in out_b["contracts"]],
        )

        # CLI benchmark end-to-end exports all 4 calibration artifacts cleanly.
        with TemporaryDirectory() as tmp:
            bm_dir = Path(tmp) / "bm_out"
            rc = pa_screener.main(
                [
                    "benchmark",
                    "--prices",
                    str(REAL_PRICES_CSV),
                    "--output-dir",
                    str(bm_dir),
                    "--step-bars",
                    "25",
                    "--max-dates",
                    "6",
                    "--min-dollar-volume",
                    "1000000",
                ]
            )
            self.assertEqual(rc, 0)
            for fname in (
                "benchmark_contracts.csv",
                "benchmark_results.csv",
                "benchmark_summary.json",
                "benchmark_report.md",
            ):
                self.assertTrue((bm_dir / fname).is_file(), f"missing {fname}")
            summary = json.loads((bm_dir / "benchmark_summary.json").read_text(encoding="utf-8"))
            self.assertIn("by_mtf_alignment", summary)
            self.assertIn("by_confidence_bucket", summary)
            self.assertIn("trap_diagnostics", summary)
            self.assertIn("pattern_leaderboard", summary)
            self.assertEqual(len(summary["results_file_sha256"]), 64)

    def test_p2_counter_weekly_mtf_gate_blocks_and_opt_out(self):
        # 120-bar strong bullish uptrend -> Weekly bias is decisively bullish.
        closes = [100.0 + i * 0.6 for i in range(120)]
        bars = _make_bars(closes, start="2025-01-02", volume=6_000_000.0)
        as_of = pd.Timestamp(bars.index[-1]).strftime("%Y-%m-%d")
        snap = analyze_symbol_as_of(
            "MTF_GATE",
            bars,
            as_of,
            repo_root=REPO_ROOT,
            config=PrefilterConfig(min_bars=60, include_weekly_context=True),
        )
        assert snap is not None
        assert snap.weekly_context is not None
        self.assertEqual(snap.weekly_context["weekly_bias"], "bullish")

        # Counter-trend Daily SHORT against bullish Weekly must be gated to valid_no_trade by default.
        counter_rev = VisionReview(
            symbol="MTF_GATE",
            as_of_date=as_of,
            label_source="ai_visual_review",
            reviewer_id="test_ai_v1",
            chart_sha256="a" * 64,
            market_cycle="broad_bull_channel",
            direction="short",
            primary_pattern="H3_L3",
            internal_label="L3",
            order_branch="stop_confirmation",
            signal_bar_offset=0,
            stop_zone_hint=float(bars["High"].iloc[-1]) + 0.5,
            obstacle_zone_hint=float(bars["Low"].iloc[-1]) - 10.0,
            confidence=0.80,
            visual_evidence="Counter-trend wedge test against strong bullish Weekly trend.",
            competing_hypothesis="Weekly bull trend likely resumes and traps shorts.",
            invalidation_condition="Break above signal bar high invalidates short.",
        )
        sel_blocked, eval_blocked = select_candidates(
            {"MTF_GATE": bars},
            {"MTF_GATE": snap},
            [counter_rev],
            config=SelectionConfig(min_space_r=0.5, block_counter_weekly_mtf=True),
        )
        self.assertEqual(len(sel_blocked), 0)
        self.assertEqual(eval_blocked[0].decision, "valid_no_trade")
        self.assertTrue(
            any(r.startswith("counter_weekly_trend:") for r in eval_blocked[0].decision_reasons)
        )

        # Opting out via block_counter_weekly_mtf=False allows it cleanly.
        sel_allowed, eval_allowed = select_candidates(
            {"MTF_GATE": bars},
            {"MTF_GATE": snap},
            [counter_rev],
            config=SelectionConfig(min_space_r=0.5, block_counter_weekly_mtf=False),
        )
        self.assertEqual(len(sel_allowed), 1)
        self.assertEqual(eval_allowed[0].decision, "actionable")

    def test_sqlite_native_data_loader_and_futu_439_retry(self):
        from io import BytesIO
        import urllib.error
        from unittest.mock import patch
        from pa_research_screener import market_fetch as mf

        bars = _make_bars([100.0 + i * 0.5 for i in range(40)], start="2025-01-02")
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "native.sqlite"
            upsert_universe_bars(db, {"NVDA": bars, "SPY": bars}, default_source="test")
            # load_ohlcv_universe natively reads .sqlite files without CSV export!
            loaded_all = load_ohlcv_universe(db)
            self.assertEqual(set(loaded_all.keys()), {"NVDA", "SPY"})
            loaded_one = load_ohlcv_universe(db, symbols=["NVDA"])
            self.assertEqual(set(loaded_one.keys()), {"NVDA"})
            self.assertEqual(len(loaded_one["NVDA"]), 40)

        # Verify Futu WebAPI retries cleanly on HTTP 439 (-12009) rate limit.
        calls = {"n": 0}
        good_json = json.dumps(
            {
                "code": 0,
                "data": {
                    "kline_list": [
                        {
                            "date": 20261230,
                            "open": 100.0,
                            "high": 102.0,
                            "low": 99.5,
                            "close": 101.5,
                            "volume": 5000000,
                        }
                    ],
                    "pagination": {"has_more": False},
                },
            }
        )

        def fake_get(url: str, *, timeout_sec: float = 12.0, headers: dict | None = None) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(
                    url, 439, "Rate Limited", {}, BytesIO(b'{"code":-12009}')
                )
            return good_json

        with patch.object(mf, "_http_get_text", side_effect=fake_get):
            res = mf.fetch_universe_from_futu_webapi(
                ["NVDA"],
                access_token="dummy_tok",
                end_date="2026-12-30",
                pace_sec=0.0,
                max_rate_limit_retries=2,
                retry_backoff_sec=0.01,
            )
        self.assertEqual(res.succeeded, ["NVDA"])
        self.assertEqual(calls["n"], 2)

    def test_cache_sync_max_fresh_and_skip_up_to_date(self):
        from unittest.mock import patch
        from pa_research_screener.market_fetch import FetchResult

        bars = _make_bars([100.0 + i * 0.5 for i in range(40)], start="2025-01-02")
        latest_str = pd.Timestamp(bars.index[-1]).strftime("%Y-%m-%d")
        fetched_batches: list[list[str]] = []

        def fake_fetch(symbols, **kwargs):
            batch = list(symbols)
            fetched_batches.append(batch)
            return FetchResult(
                universe={s: bars for s in batch},
                succeeded=batch,
                failed={},
                source_used={s: "tiingo_daily_v1" for s in batch},
                fetched_at="2026-12-31T00:00:00Z",
            )

        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "batch_sync.sqlite"
            # Seed AAPL already up-to-date through latest_str.
            upsert_universe_bars(db, {"AAPL": bars}, default_source="seed")

            with patch.object(pa_screener, "fetch_universe_daily_ohlcv", side_effect=fake_fetch):
                rc = pa_screener.main(
                    [
                        "cache-sync",
                        "--cache-db",
                        str(db),
                        "--source",
                        "tiingo",
                        "--symbols",
                        "AAPL,MSFT,NVDA,AMZN,META",
                        "--no-benchmarks",
                        "--as-of-date",
                        latest_str,
                        "--max-fresh",
                        "2",
                    ]
                )
            self.assertEqual(rc, 0)
            # AAPL is already >= latest_str so skipped; only 2 fresh symbols (MSFT, NVDA) fetched!
            self.assertEqual(fetched_batches, [["MSFT", "NVDA"]])
            stats = get_cache_stats(db)
            self.assertEqual(stats["symbol_count"], 3)

    def test_nautilus_cross_engine_parity_portfolio_and_cli(self):
        from pa_research_screener.nautilus_verifier import (
            NautilusPortfolioConfig,
            compute_bootstrap_and_monte_carlo,
            is_nautilus_available,
            run_nautilus_portfolio_backtest,
            verify_contracts_with_nautilus,
        )

        # Pure NumPy Bootstrap & Monte Carlo works regardless of optional Nautilus installation
        boot = compute_bootstrap_and_monte_carlo(
            [2.0, -1.0, 2.0, 1.5, -1.0, 2.0, 2.0, -1.0, 1.8, 2.0],
            [0.02, -0.01, 0.02, 0.015, -0.01, 0.02, 0.02, -0.01, 0.018, 0.02],
            iterations=500,
            seed=7,
        )
        self.assertEqual(boot["sample_size"], 10)
        self.assertIsNotNone(boot["mean_R_ci95"])
        self.assertLess(boot["p_value_mean_R_le_zero"], 0.15)
        self.assertGreaterEqual(boot["mc_p95_max_dd_pct"], boot["mc_median_max_dd_pct"])

        if not is_nautilus_available():
            self.skipTest("optional nautilus_trader not installed")

        # 1. Synthetic Long stop_confirmation (hits TP) & Short stop_confirmation (hits SL) parity check
        dates = pd.bdate_range("2025-01-02", periods=12)
        long_df = pd.DataFrame(
            {
                "Open": [99.0, 99.5, 100.0, 100.5, 101.2, 105.0, 106.0, 106.5, 107.0, 107.5, 108.0, 108.5],
                "High": [100.0, 100.5, 101.0, 102.0, 106.2, 106.5, 107.0, 107.5, 108.0, 108.5, 109.0, 109.5],
                "Low": [98.5, 99.0, 99.0, 100.2, 101.0, 104.5, 105.5, 106.0, 106.5, 107.0, 107.5, 108.0],
                "Close": [99.5, 100.0, 100.5, 101.5, 105.5, 106.0, 106.5, 107.0, 107.5, 108.0, 108.5, 109.0],
                "Volume": [2_000_000.0] * 12,
            },
            index=dates,
        )
        short_df = pd.DataFrame(
            {
                "Open": [201.0, 200.5, 200.0, 199.5, 198.5, 204.0, 205.0, 205.5, 206.0, 206.5, 207.0, 207.5],
                "High": [201.5, 201.0, 201.0, 200.0, 203.0, 205.5, 206.0, 206.5, 207.0, 207.5, 208.0, 208.5],
                "Low": [200.0, 199.5, 199.0, 198.0, 198.0, 203.0, 204.0, 204.5, 205.0, 205.5, 206.0, 206.5],
                "Close": [200.5, 200.0, 199.5, 198.8, 202.5, 205.0, 205.5, 206.0, 206.5, 207.0, 207.5, 208.0],
                "Volume": [2_000_000.0] * 12,
            },
            index=dates,
        )
        dec_date = dates[2].strftime("%Y-%m-%d")
        c_long = AiReplayContract(
            sample_id="nt_long_1",
            symbol="AAPL",
            decision_date=dec_date,
            direction="long",
            primary_pattern="ABC_CONT",
            internal_label="H2",
            market_cycle="broad_bull_channel",
            order_branch="stop_confirmation",
            entry_trigger=101.05,
            structural_stop=99.00,
            first_obstacle=104.50,
            target_price=105.15,
            max_hold_bars=8,
            gap_policy="skip",
            label_source="algorithmic_heuristic_v1",
            reviewer_id="test_nt",
            daily_context_window="short_window_lt_2y",
            event_context="none",
            lineage_id="lin_nt_long_1",
            confidence=0.80,
        )
        c_short = AiReplayContract(
            sample_id="nt_short_1",
            symbol="MSFT",
            decision_date=dec_date,
            direction="short",
            primary_pattern="ABC_CONT",
            internal_label="L2",
            market_cycle="broad_bear_channel",
            order_branch="stop_confirmation",
            entry_trigger=198.95,
            structural_stop=201.50,
            first_obstacle=194.00,
            target_price=193.85,
            max_hold_bars=8,
            gap_policy="skip",
            label_source="algorithmic_heuristic_v1",
            reviewer_id="test_nt",
            daily_context_window="short_window_lt_2y",
            event_context="none",
            lineage_id="lin_nt_short_1",
            confidence=0.72,
        )
        synth_univ = {"AAPL": long_df, "MSFT": short_df, "SPY": long_df}
        parity = verify_contracts_with_nautilus([c_long, c_short], synth_univ, commission=0.0)
        ps = parity["summary"]
        self.assertEqual(ps["fill_agreement_pct"], 100.0)
        self.assertEqual(ps["exit_reason_agreement_pct"], 100.0)
        self.assertLessEqual(ps["median_abs_entry_diff_bps"], 1.0)
        self.assertLessEqual(ps["mean_abs_r_diff"], 0.05)

        # 2. Unified multi-stock portfolio backtest with R-sizing, slot cap, costs & SPY benchmark
        port = run_nautilus_portfolio_backtest(
            [c_long, c_short],
            synth_univ,
            config=NautilusPortfolioConfig(
                initial_cash=100_000.0,
                risk_per_trade_pct=0.01,
                max_open_positions=5,
                commission_bps=2.0,
                slippage_bps=3.0,
                bootstrap_iterations=200,
            ),
        )
        self.assertEqual(port["trade_summary"]["executed_trades"], 2)
        self.assertEqual(port["trade_summary"]["wins"], 1)
        self.assertEqual(port["trade_summary"]["losses"], 1)
        self.assertGreater(port["trade_summary"]["total_net_pnl_usd"], 0.0)
        self.assertIsNotNone(port["portfolio_metrics"]["benchmark_total_return_pct"])

        # 3. CLI `nautilus-verify` end-to-end export on REAL_PRICES_CSV
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "nt_cli"
            rc = pa_screener.main(
                [
                    "nautilus-verify",
                    "--prices",
                    str(REAL_PRICES_CSV),
                    "--output-dir",
                    str(out_dir),
                    "--step-bars",
                    "40",
                    "--max-dates",
                    "4",
                    "--min-dollar-volume",
                    "1000000",
                    "--bootstrap-iterations",
                    "200",
                ]
            )
            self.assertEqual(rc, 0)
            for fname in (
                "nautilus_parity_audit.csv",
                "nautilus_portfolio_positions.csv",
                "nautilus_portfolio_equity.csv",
                "nautilus_verification_summary.json",
                "nautilus_verification_report.md",
            ):
                self.assertTrue((out_dir / fname).is_file(), f"missing {fname}")

    def test_counter_market_regime_gate_and_bop_swing_profile(self):
        from dataclasses import replace
        from pa_research_screener.models import SymbolMetadata
        from pa_research_screener.selector import STRATEGY_PROFILES, resolve_strategy_profile

        # 1. Verify calibrated strategy profiles
        bop_p = resolve_strategy_profile("bop_swing")
        self.assertEqual(bop_p.enabled_patterns, ("BOP",))
        self.assertEqual(bop_p.default_rr_target, 2.5)
        self.assertEqual(bop_p.max_hold_bars, 25)
        self.assertEqual(bop_p.entry_expiry_bars, 3)
        self.assertTrue(bop_p.block_counter_weekly_mtf)
        self.assertTrue(bop_p.block_counter_market_regime)
        self.assertEqual(bop_p.risk_per_trade_pct, 0.01)
        self.assertEqual(bop_p.max_open_positions, 5)

        growth_p = resolve_strategy_profile("bop_swing_growth")
        self.assertEqual(growth_p.risk_per_trade_pct, 0.015)
        self.assertEqual(growth_p.max_open_positions, 6)
        self.assertIn("default", STRATEGY_PROFILES)
        with self.assertRaises(ValueError):
            resolve_strategy_profile("nonexistent_profile")

        # 2. Verify counter-Market Regime hard gate in select_candidates
        closes = [100.0 - i * 0.4 for i in range(90)]
        bars = _make_bars(closes, start="2025-01-02", volume=6_000_000.0)
        as_of = pd.Timestamp(bars.index[-1]).strftime("%Y-%m-%d")
        snap = analyze_symbol_as_of(
            "MKT_GATE",
            bars,
            as_of,
            repo_root=REPO_ROOT,
            metadata=SymbolMetadata(symbol="MKT_GATE", market_state="bullish"),
            config=PrefilterConfig(min_bars=60, include_weekly_context=True),
        )
        assert snap is not None
        short_rev = VisionReview(
            symbol="MKT_GATE",
            as_of_date=as_of,
            label_source="ai_visual_review",
            reviewer_id="test_ai_v1",
            chart_sha256="b" * 64,
            market_cycle="broad_bear_channel",
            direction="short",
            primary_pattern="BOP",
            internal_label="none",
            order_branch="stop_confirmation",
            signal_bar_offset=0,
            stop_zone_hint=float(bars["High"].iloc[-1]) + 0.5,
            obstacle_zone_hint=float(bars["Low"].iloc[-1]) - 10.0,
            confidence=0.80,
            visual_evidence="Short BOP test while broad market regime is bullish.",
            competing_hypothesis="Broad bull market lifts laggards and traps shorts.",
            invalidation_condition="Break above signal bar high invalidates short.",
        )

        # Default: bullish market_state blocks short setup
        sel_blk, eval_blk = select_candidates(
            {"MKT_GATE": bars},
            {"MKT_GATE": snap},
            [short_rev],
            config=SelectionConfig(min_space_r=0.5, block_counter_market_regime=True),
        )
        self.assertEqual(len(sel_blk), 0)
        self.assertEqual(eval_blk[0].decision, "valid_no_trade")
        self.assertTrue(
            any(r.startswith("counter_market_regime:") for r in eval_blk[0].decision_reasons)
        )

        # Opt-out allows counter-market short cleanly
        sel_opt, eval_opt = select_candidates(
            {"MKT_GATE": bars},
            {"MKT_GATE": snap},
            [short_rev],
            config=SelectionConfig(min_space_r=0.5, block_counter_market_regime=False),
        )
        self.assertEqual(len(sel_opt), 1)
        self.assertEqual(eval_opt[0].decision, "actionable")

        # Mixed/neutral market_state allows short even when gate is enabled
        mixed_snap = replace(snap, metadata=replace(snap.metadata, market_state="mixed"))
        sel_mix, _ = select_candidates(
            {"MKT_GATE": bars},
            {"MKT_GATE": mixed_snap},
            [short_rev],
            config=SelectionConfig(min_space_r=0.5, block_counter_market_regime=True),
        )
        self.assertEqual(len(sel_mix), 1)

        # 3. CLI benchmark --strategy-profile bop_swing end-to-end check
        with TemporaryDirectory() as tmp:
            bm_dir = Path(tmp) / "bop_bm"
            rc = pa_screener.main(
                [
                    "benchmark",
                    "--prices",
                    str(REAL_PRICES_CSV),
                    "--output-dir",
                    str(bm_dir),
                    "--strategy-profile",
                    "bop_swing",
                    "--step-bars",
                    "40",
                    "--max-dates",
                    "6",
                    "--min-dollar-volume",
                    "1000000",
                ]
            )
            self.assertEqual(rc, 0)
            summary = json.loads((bm_dir / "benchmark_summary.json").read_text(encoding="utf-8"))
            cfg_out = summary["benchmark_scope"]["config"]
            self.assertEqual(cfg_out["enabled_patterns"], ["BOP"])
            self.assertEqual(cfg_out["default_rr_target"], 2.5)
            self.assertEqual(cfg_out["max_hold_bars"], 25)
            self.assertTrue(cfg_out["block_counter_market_regime"])

    def test_web_select_macro_gate_and_strategy_profile_parity(self):
        from pa_research_screener.web_pipeline import (
            WebChartReview,
            WebSelectionConfig,
            select_web_candidates,
        )

        rev_bop_short = WebChartReview(
            symbol="TESTBOP",
            as_of_date="2026-12-31",
            source_site="tradingview",
            chart_url="https://www.tradingview.com/chart/?symbol=TESTBOP",
            captured_at="2026-12-31T22:00:00Z",
            label_source="ai_visual_review",
            reviewer_id="test_web",
            market_cycle="broad_bear_channel",
            direction="short",
            primary_pattern="BOP",
            internal_label="none",
            chart_image_paths=["chart.png"],
            daily_context_window=">=2y",
            ema20_slope="down",
            ema50_slope="down",
            market_state="bullish",
            weekly_trend="bear",
            order_branch="stop_confirmation",
            price_precision="ohlc_legend_exact",
            entry_price=100.0,
            structural_stop=105.0,
            first_obstacle=85.0,
            first_obstacle_label="prior_swing_low",
            confidence=0.80,
            visual_evidence="Clean breakdown pullback.",
            competing_hypothesis="Broad bull market squeezes shorts.",
            invalidation_condition="Close above 105.",
        )
        rev_abc_long = WebChartReview(
            symbol="TESTABC",
            as_of_date="2026-12-31",
            source_site="tradingview",
            chart_url="https://www.tradingview.com/chart/?symbol=TESTABC",
            captured_at="2026-12-31T22:00:00Z",
            label_source="ai_visual_review",
            reviewer_id="test_web",
            market_cycle="strong_bull_trend",
            direction="long",
            primary_pattern="ABC_CONT",
            internal_label="H2",
            chart_image_paths=["chart2.png"],
            daily_context_window=">=2y",
            ema20_slope="up",
            ema50_slope="up",
            market_state="bullish",
            weekly_trend="bull",
            order_branch="stop_confirmation",
            price_precision="ohlc_legend_exact",
            entry_price=100.0,
            structural_stop=95.0,
            first_obstacle=115.0,
            first_obstacle_label="prior_high",
            confidence=0.80,
            visual_evidence="Controlled H2 bull pullback.",
            competing_hypothesis="Deepening range.",
            invalidation_condition="Break below 95.",
        )

        # Macro gate blocks short BOP in bullish market; enabled_patterns=("BOP",) rejects ABC_CONT
        sel, evaluated = select_web_candidates(
            [rev_bop_short, rev_abc_long],
            repo_root=REPO_ROOT,
            config=WebSelectionConfig(
                enabled_patterns=("BOP",),
                block_counter_market_regime=True,
                default_rr_target=2.5,
            ),
        )
        self.assertEqual(len(sel), 0)
        by_sym = {c.symbol: c for c in evaluated}
        self.assertEqual(by_sym["TESTBOP"].decision, "valid_no_trade")
        self.assertTrue(any("counter_market_regime:bullish" in r for r in by_sym["TESTBOP"].decision_reasons))
        self.assertEqual(by_sym["TESTABC"].decision, "rejected")
        self.assertTrue(any("pattern_not_in_profile:ABC_CONT" in r for r in by_sym["TESTABC"].decision_reasons))

        # Market override works when review leaves market_state='unknown'
        sel_all, _ = select_web_candidates(
            [rev_abc_long],
            repo_root=REPO_ROOT,
            config=WebSelectionConfig(block_counter_market_regime=True),
        )
        self.assertEqual(len(sel_all), 1)
        self.assertEqual(sel_all[0].decision, "actionable")

    def test_signal_bar_quality_gates_and_earliest_bar_dates(self):
        from dataclasses import replace
        from pa_research_screener.cache_store import get_earliest_bar_dates, upsert_symbol_bars
        from pa_research_screener.models import VisionReview
        from pa_research_screener.prefilter import PrefilterConfig, analyze_symbol_as_of
        from pa_research_screener.selector import SelectionConfig, select_candidates

        bars = _make_bars([100.0 + i * 0.4 for i in range(90)], start="2025-01-02", volume=6_000_000.0)
        as_of = bars.index[-1].strftime("%Y-%m-%d")
        snap = analyze_symbol_as_of(
            "SIGQ",
            bars,
            as_of,
            repo_root=REPO_ROOT,
            config=PrefilterConfig(min_bars=40, min_avg_20d_dollar_volume_usd=1_000_000.0),
        )
        self.assertIsNotNone(snap)
        self.assertGreaterEqual(snap.signal_body_ratio, 0.0)
        self.assertLessEqual(snap.signal_body_ratio, 1.0)
        self.assertGreaterEqual(snap.signal_close_pos, 0.0)
        self.assertLessEqual(snap.signal_close_pos, 1.0)

        weak_snap = replace(snap, signal_body_ratio=0.12, signal_close_pos=0.35, ema20_distance_atr=3.5)
        rev = VisionReview(
            symbol="SIGQ",
            as_of_date=as_of,
            label_source="ai_visual_review",
            reviewer_id="test_ai_v1",
            chart_sha256="c" * 64,
            market_cycle="strong_bull_trend",
            direction="long",
            primary_pattern="ABC_CONT",
            internal_label="H2",
            a_leg_quality="ordinary",
            b_leg_class="controlled",
            order_branch="stop_confirmation",
            signal_bar_offset=0,
            stop_zone_hint=float(bars["Low"].iloc[-1]) - 0.5,
            obstacle_zone_hint=float(bars["High"].iloc[-1]) + 15.0,
            confidence=0.80,
            visual_evidence="Weak doji signal bar test.",
            competing_hypothesis="Stalled pullback.",
            invalidation_condition="Break below pullback low.",
        )
        sel, evaluated = select_candidates(
            {"SIGQ": bars},
            {"SIGQ": weak_snap},
            [rev],
            config=SelectionConfig(
                min_space_r=0.5,
                min_signal_body_ratio=0.40,
                min_signal_close_strength=0.60,
                max_ema20_extension_atr=2.5,
                require_strong_a_leg=True,
                block_counter_weekly_mtf=False,
                block_counter_market_regime=False,
            ),
        )
        self.assertEqual(len(sel), 0)
        self.assertEqual(evaluated[0].decision, "observation_only")
        reasons_joined = " ".join(evaluated[0].decision_reasons)
        self.assertIn("weak_signal_bar_body", reasons_joined)
        self.assertIn("weak_signal_bar_close", reasons_joined)
        self.assertIn("ema20_overextended", reasons_joined)
        self.assertIn("abc_leg_quality_gate", reasons_joined)

        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "cache.sqlite"
            upsert_symbol_bars(db, "SIGQ", bars, source="unit_test")
            earliest = get_earliest_bar_dates(db, ["SIGQ"])
            self.assertEqual(earliest["SIGQ"], bars.index[0].strftime("%Y-%m-%d"))

    def test_nautilus_trade_management_walk_forward_and_tearsheet(self):
        from pa_research_screener.nautilus_verifier import (
            NautilusPortfolioConfig,
            export_nautilus_verification_bundle,
            is_nautilus_available,
            run_nautilus_portfolio_backtest,
            run_nautilus_walk_forward,
        )

        if not is_nautilus_available():
            self.skipTest("nautilus_trader not installed")

        # Build synthetic 35-bar series: rises to +1.3R, then drops back to entry (tests BE + partial TP)
        dates = pd.bdate_range("2025-01-02", periods=35)
        rows = []
        for i in range(35):
            if i < 5:
                o, h, l, c = 98.0, 99.5, 97.5, 99.0
            elif i == 5:
                # decision bar: trigger 100, stop 95 (1R = 5), target 112.5 (2.5R)
                o, h, l, c = 99.0, 99.8, 95.0, 99.5
            elif i == 6:
                # entry fill at 100
                o, h, l, c = 99.6, 102.0, 99.0, 101.5
            elif i == 7:
                # hits +1.3R (106.5) -> fills partial TP at 105 and triggers BE stop at 100
                o, h, l, c = 102.0, 106.5, 101.5, 106.0
            elif i == 8:
                # reverses back down through 100 -> stopped out at breakeven (instead of 95!)
                o, h, l, c = 105.0, 105.2, 97.0, 98.0
            else:
                o, h, l, c = 97.0, 98.0, 96.0, 97.5
            rows.append({"Open": o, "High": h, "Low": l, "Close": c, "Volume": 2_000_000.0})
        df = pd.DataFrame(rows, index=dates)

        contract = AiReplayContract(
            sample_id="TM-TEST-001",
            symbol="TMTEST",
            decision_date=dates[5].strftime("%Y-%m-%d"),
            direction="long",
            primary_pattern="BOP",
            internal_label="none",
            market_cycle="strong_bull_trend",
            order_branch="stop_confirmation",
            entry_trigger=100.0,
            structural_stop=95.0,
            first_obstacle=112.5,
            target_price=112.5,
            max_hold_bars=20,
            gap_policy="skip",
            label_source="ai_visual_review",
            reviewer_id="unit_test",
            daily_context_window=">=2y",
            event_context="clear",
            lineage_id="TMTEST:BOP:1",
            daily_ema20_slope="up",
            daily_ema50_slope="up",
            h_l_ema_slope_gate="not_applicable",
            meta_confluence="absent",
            meta_zone="none",
            meta_components="",
            pre_entry_space_R=2.5,
            space_status="strict_ge_1R",
            chart_sha256="d" * 64,
            confidence=0.80,
        )

        # Fixed baseline loses -1R on bar 8 drop to 97 (wait low=97 stays >95, so falls to time_exit)
        # With partial_tp=1.0R + breakeven=1.0R, bar 7 locks +1R on 50% and bar 8 exits remaining 50% at BE!
        cfg_tm = NautilusPortfolioConfig(
            initial_cash=100_000.0,
            risk_per_trade_pct=0.01,
            commission_bps=0.0,
            slippage_bps=0.0,
            partial_take_profit_r=1.0,
            partial_take_profit_frac=0.5,
            breakeven_at_r=1.0,
            bootstrap_iterations=100,
        )
        out = run_nautilus_portfolio_backtest([contract], {"TMTEST": df, "SPY": df}, config=cfg_tm)
        self.assertEqual(out["trade_summary"]["executed_trades"], 1)
        pos = out["positions"][0]
        self.assertGreater(pos["net_pnl_usd"], 0.0)
        self.assertIn("partial_tp", pos["exit_reason"])

        wf = run_nautilus_walk_forward([contract], {"TMTEST": df, "SPY": df}, config=cfg_tm, n_folds=2)
        self.assertGreaterEqual(wf["n_folds"], 1)

        with TemporaryDirectory() as tmp:
            bundle = export_nautilus_verification_bundle(
                tmp,
                portfolio_output=out,
                walk_forward_output=wf,
                render_tearsheet=True,
            )
            ts_png = Path(bundle["tearsheet_png"])
            self.assertTrue(ts_png.is_file())
            self.assertGreater(ts_png.stat().st_size, 5_000)
            md_text = Path(bundle["report_md"]).read_text(encoding="utf-8")
            self.assertIn("Walk-Forward Out-of-Sample Stability", md_text)
            self.assertIn("Survivorship Bias", md_text)


if __name__ == "__main__":
    unittest.main()
