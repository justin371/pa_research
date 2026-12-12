"""Synthetic behavioral checks, not price-action accuracy or trading results."""

from copy import deepcopy
import csv
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from pa_source_binding import load_source_module

SOURCE = Path(__file__).resolve().parents[1] / "ai_entry_research.py"
adapter = load_source_module(SOURCE, "_test_ai_entry_adapter", "AI entry research adapter")
ResearchInputError = adapter.ResearchInputError
assess_geometry = adapter.assess_geometry
freeze_hypothesis = adapter.freeze_hypothesis
replay_hypothesis = adapter.replay_hypothesis


def bar(day, op, high, low, close):
    return dict(Symbol="TEST", Date=f"2024-01-{day:02}", Open=op, High=high,
                Low=low, Close=close, Volume=100)


def fixture():
    p = dict(id="synthetic", symbol="TEST", reviewer_model="test-double",
             label_source="ai_chart_review", visual_admission="candidate", pattern_hypothesis="synthetic pullback",
             premise="synthetic only", invalidation="below selected pivot",
             cost_assumption="synthetic fixed per-fill costs", timeframe="Daily",
             session_state="historical_close", order_branch="stop_confirmation", gap_policy="skip",
             direction="long", decision_date="2024-01-04", stop_anchor_date="2024-01-03",
             obstacle_anchor_date="2024-01-02", tick_size="1", slippage_per_fill="0.1",
             fee_per_share_per_fill="0.05", minimum_net_R="2", entry_valid_bars=2, max_hold_bars=3)
    return p, [bar(2, 105, 114, 100, 105), bar(3, 101, 105, 98, 101), bar(4, 100, 101, 99, 100)]


def mirror(rows):
    return [dict(row, Open=200-row["Open"], High=200-row["Low"],
                 Low=200-row["High"], Close=200-row["Close"]) for row in rows]


class AIEntryResearchTests(unittest.TestCase):
    def test_long_short_cost_geometry_and_obstacle_exit_are_symmetric(self):
        p, prefix = fixture()
        future = [bar(5, 101, 104, 100, 103), bar(6, 104, 115, 103, 114)]
        for direction in ("long", "short"):
            with self.subTest(direction=direction):
                p["direction"] = direction
                data = prefix if direction == "long" else mirror(prefix)
                g = assess_geometry(p, data)
                self.assertEqual(Decimal(g["net_risk_per_share"]), Decimal("5.30"))
                self.assertEqual(Decimal(g["net_reward_per_share"]), Decimal("11.70"))
                self.assertEqual(Decimal(g["net_R"]), Decimal("11.7")/Decimal("5.3"))
                out = replay_hypothesis(freeze_hypothesis(p, data, b"synthetic chart"),
                                        b"synthetic chart", future if direction == "long" else mirror(future))
                self.assertEqual(out["status"], "first_obstacle")
                self.assertEqual(out["realized_R"], g["net_R"])
                self.assertFalse(out["trade_authorized"])

    def test_rejects_future_anchors_and_future_in_the_decision_prefix(self):
        p, prefix = fixture()
        for key in ("stop_anchor_date", "obstacle_anchor_date"):
            altered = dict(p, **{key: "2024-01-05"})
            with self.subTest(key=key), self.assertRaises(ResearchInputError):
                assess_geometry(altered, prefix)
        with self.assertRaises(ResearchInputError):
            assess_geometry(p, prefix + [bar(5, 100, 150, 90, 140)])
        with self.assertRaises(ResearchInputError):
            assess_geometry(dict(p, obstacle_anchor_date=p["decision_date"]), prefix)

    def test_future_changes_do_not_change_frozen_assessment(self):
        p, prefix = fixture()
        frozen = freeze_hypothesis(p, prefix, b"synthetic chart")
        before = deepcopy(frozen)
        replay_hypothesis(frozen, b"synthetic chart", [bar(5, 101, 115, 100, 114)])
        replay_hypothesis(frozen, b"synthetic chart", [bar(5, 96, 100, 95, 98)])
        self.assertEqual(frozen, before)
        p["minimum_net_R"] = "999"
        prefix[-1]["High"] = 999
        self.assertEqual(frozen, before)

    def test_missing_costs_bad_values_and_false_human_provenance_are_rejected(self):
        p, prefix = fixture()
        mutations = [("slippage_per_fill", None), ("tick_size", 0), ("fee_per_share_per_fill", -1),
                     ("minimum_net_R", "NaN"), ("slippage_per_fill", "Infinity"),
                     ("entry_valid_bars", True), ("max_hold_bars", 0),
                     ("label_source", "human_chart_review"), ("order_branch", "limit_retest"),
                     ("gap_policy", "accept_open"), ("slippage_per_fill", 1000)]
        for key, value in mutations:
            with self.subTest(key=key, value=value), self.assertRaises(ResearchInputError):
                assess_geometry(dict(p, **{key: value}), prefix)

    def test_bad_price_order_and_bar_sequences_are_rejected(self):
        p, prefix = fixture()
        cases = [prefix + [prefix[-1]], list(reversed(prefix)),
                 [dict(prefix[0], High=1)] + prefix[1:],
                 [dict(prefix[0], Symbol="OTHER")] + prefix[1:],
                 [dict(prefix[0], High=106)] + prefix[1:]]
        # A nearer obstacle may be valid but below the explicit quality threshold.
        for rows in cases[:-1]:
            with self.subTest(rows=rows), self.assertRaises(ResearchInputError):
                assess_geometry(p, rows)
        self.assertFalse(assess_geometry(p, cases[-1])["geometry_meets_threshold"])
        with self.assertRaises(ResearchInputError):
            assess_geometry(dict(p, direction="short"), prefix)

    def test_freeze_tampering_and_chart_replacement_fail(self):
        p, prefix = fixture()
        frozen = freeze_hypothesis(p, prefix, b"synthetic chart")
        changed = deepcopy(frozen)
        changed["record"]["proposal"]["minimum_net_R"] = "0.1"
        with self.assertRaises(ResearchInputError):
            replay_hypothesis(changed, b"synthetic chart", [])
        with self.assertRaises(ResearchInputError):
            replay_hypothesis(frozen, b"different chart", [])

    def test_pending_entry_expiry_gap_cancel_and_ambiguous_order(self):
        p, prefix = fixture()
        frozen = freeze_hypothesis(p, prefix, b"synthetic chart")
        cases = [([], "awaiting_data"),
                 ([bar(5, 101, 101, 99, 100), bar(6, 100, 101, 99, 100), bar(7, 100, 120, 99, 115)], "entry_expired"),
                 ([bar(5, 103, 105, 100, 104)], "entry_gap_skipped"),
                 ([bar(5, 96, 103, 95, 102)], "cancelled_before_entry"),
                 ([bar(5, 100, 101, 96, 99)], "cancelled_before_entry"),
                 ([bar(5, 100, 103, 96, 102)], "ambiguous_entry_stop_order")]
        for rows, status in cases:
            with self.subTest(status=status):
                out = replay_hypothesis(frozen, b"synthetic chart", rows)
                self.assertEqual(out["status"], status)
                self.assertIsNone(out["realized_R"])
                self.assertIsNone(out["entry_date"])

    def test_entry_at_open_orders_entry_but_not_stop_and_target(self):
        p, prefix = fixture()
        frozen = freeze_hypothesis(p, prefix, b"synthetic chart")
        out = replay_hypothesis(frozen, b"synthetic chart", [bar(5, 102, 104, 96, 100)])
        self.assertEqual(out["status"], "structural_stop")
        self.assertEqual(Decimal(out["realized_R"]), -1)
        out = replay_hypothesis(frozen, b"synthetic chart", [bar(5, 102, 115, 96, 100)])
        self.assertEqual(out["status"], "ambiguous_stop_obstacle_order")
        self.assertEqual(out["entry_date"], "2024-01-05")
        self.assertIsNone(out["realized_R"])

    def test_post_entry_gaps_ambiguity_and_time_exit(self):
        p, prefix = fixture()
        frozen = freeze_hypothesis(p, prefix, b"synthetic chart")
        entry = bar(5, 101, 104, 100, 103)
        cases = [(bar(6, 95, 100, 94, 99), "stop_gap"),
                 (bar(6, 116, 118, 113, 117), "first_obstacle"),
                 (bar(6, 103, 115, 96, 104), "ambiguous_stop_obstacle_order")]
        for row, status in cases:
            with self.subTest(status=status):
                out = replay_hypothesis(frozen, b"synthetic chart", [entry, row])
                self.assertEqual(out["status"], status)
                if status == "stop_gap":
                    self.assertLess(Decimal(out["realized_R"]), -1)
        out = replay_hypothesis(frozen, b"synthetic chart", [entry])
        self.assertEqual(out["status"], "open_at_data_end")
        out = replay_hypothesis(frozen, b"synthetic chart", [entry, bar(6, 103, 105, 101, 104), bar(7, 104, 106, 103, 105)])
        self.assertEqual(out["status"], "time_exit")
        self.assertEqual(out["exit_date"], "2024-01-07")

    def test_insufficient_net_space_never_enters_and_overlap_is_rejected(self):
        p, prefix = fixture()
        p["minimum_net_R"] = "3"
        frozen = freeze_hypothesis(p, prefix, b"synthetic chart")
        self.assertEqual(replay_hypothesis(frozen, b"synthetic chart", [bar(5, 101, 115, 100, 114)])["status"], "geometry_rejected")
        with self.assertRaises(ResearchInputError):
            replay_hypothesis(frozen, b"synthetic chart", prefix[-1:])

    def test_visual_rejection_cannot_be_overridden_by_large_reward(self):
        p, prefix = fixture()
        p["visual_admission"] = "rejected"
        frozen = freeze_hypothesis(p, prefix, b"synthetic chart")
        self.assertTrue(frozen["record"]["assessment"]["geometry_meets_threshold"])
        out = replay_hypothesis(frozen, b"synthetic chart", [bar(5, 101, 115, 100, 114)])
        self.assertEqual(out["status"], "visual_rejected")
        self.assertIsNone(out["entry_date"])

    def test_source_changes_and_direct_unbound_freezes_are_rejected(self):
        import ai_entry_research as unbound
        p, prefix = fixture()
        with self.assertRaises(RuntimeError):
            unbound.freeze_hypothesis(p, prefix, b"synthetic chart")
        with TemporaryDirectory() as directory:
            source = Path(directory) / SOURCE.name
            source.write_bytes(SOURCE.read_bytes())
            bound = load_source_module(source, "_test_changed_ai_adapter", "AI entry research adapter")
            frozen = bound.freeze_hypothesis(p, prefix, b"synthetic chart")
            source.write_bytes(source.read_bytes() + b"\n# changed after freeze\n")
            with self.assertRaises(RuntimeError):
                bound.replay_hypothesis(frozen, b"synthetic chart", [])
            reloaded = load_source_module(source, "_test_new_ai_adapter", "AI entry research adapter")
            with self.assertRaises(ValueError):
                reloaded.replay_hypothesis(frozen, b"synthetic chart", [])

    def test_cli_freeze_replay_and_prefix_replacement(self):
        p, prefix = fixture()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "proposal.json").write_text(json.dumps(p), encoding="utf-8")
            (root / "chart.png").write_bytes(b"synthetic chart")
            prices = prefix + [bar(5, 101, 115, 100, 114)]

            def write_prices():
                with (root / "prices.csv").open("w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=list(prices[0]))
                    writer.writeheader()
                    writer.writerows(prices)

            def run(mode, input_name, output_name):
                return subprocess.run([sys.executable, str(SOURCE.parent / "scripts" / "pa_ai_entry_research.py"),
                    mode, "--input", str(root/input_name), "--prices", str(root/"prices.csv"),
                    "--chart", str(root/"chart.png"), "--output", str(root/output_name)],
                    capture_output=True, text=True, timeout=30)

            write_prices()
            self.assertEqual(run("freeze", "proposal.json", "frozen.json").returncode, 0)
            self.assertEqual(run("replay", "frozen.json", "replayed.json").returncode, 0)
            self.assertEqual(json.loads((root/"replayed.json").read_text())["status"], "first_obstacle")
            self.assertNotEqual(run("freeze", "proposal.json", "frozen.json").returncode, 0)
            prices[0]["High"] = 115
            write_prices()
            result = run("replay", "frozen.json", "changed.json")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("visible price prefix differs", result.stderr)
            self.assertFalse((root/"changed.json").exists())

            # A duplicate column can otherwise hide a conflicting value before
            # the canonical prefix is computed, even with a valid final field.
            price_path = root / "prices.csv"
            lines = price_path.read_text(encoding="utf-8").splitlines()
            lines[0] = "High," + lines[0]
            lines[1:] = ["999," + line for line in lines[1:]]
            price_path.write_text("\n".join(lines), encoding="utf-8")
            result = run("freeze", "proposal.json", "ambiguous.json")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("duplicate price columns", result.stderr)
            self.assertFalse((root / "ambiguous.json").exists())


if __name__ == "__main__":
    unittest.main()
