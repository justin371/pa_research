"""Unit, zero-lookahead, boundary, and end-to-end tests for pa_research_screener."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import pandas as pd

from pa_research_screener.chart_renderer import render_review_chart
from pa_research_screener.data_loader import (
    compute_earnings_within_3_sessions,
    load_ohlcv_universe,
)
from pa_research_screener.market_fetch import (
    parse_stooq_csv,
    parse_yahoo_chart_json,
)
from pa_research_screener.universe import DEFAULT_US_LIQUID_UNIVERSE, load_universe_symbols
from pa_research_screener.geometry import snap_trade_geometry
from pa_research_screener.models import AiReplayContract, VisionReview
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


if __name__ == "__main__":
    unittest.main()
