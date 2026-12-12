#!/usr/bin/env python3
"""Source-bound CLI for isolated AI entry research; no broker connectivity."""

import argparse
import hashlib
from io import StringIO
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from pa_csv import ohlcv_rows
from pa_source_binding import load_source_module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("freeze", "replay"))
    parser.add_argument("--input", type=Path, required=True, help="proposal JSON or frozen receipt JSON")
    parser.add_argument("--prices", type=Path, required=True, help="archived OHLCV CSV, including visible prefix")
    parser.add_argument("--chart", type=Path, required=True, help="actually inspected cutoff chart")
    parser.add_argument("--output", type=Path, required=True, help="new output file; never overwritten")
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(f"refusing to overwrite {args.output}")
    adapter = load_source_module(ROOT / "ai_entry_research.py", "_source_bound_ai_entry", "AI entry research adapter")
    payload = json.loads(args.input.read_text(encoding="utf-8"))
    proposal = payload if args.mode == "freeze" else payload["record"]["proposal"]
    data = args.prices.read_bytes()
    rows = sorted((row for row in ohlcv_rows(StringIO(data.decode("utf-8-sig"), newline=""))
                   if row["Symbol"] == proposal["symbol"]), key=lambda row: row["Date"])
    prefix = [row for row in rows if row["Date"] <= proposal["decision_date"]]
    chart = args.chart.read_bytes()
    if args.mode == "freeze":
        proposal = dict(proposal, price_source_sha256=hashlib.sha256(data).hexdigest())
        result = adapter.freeze_hypothesis(proposal, prefix, chart)
    else:
        if adapter.canonical_bars(prefix, proposal["symbol"]) != payload["record"]["prefix"]:
            raise ValueError("visible price prefix differs from the frozen evidence")
        future = [row for row in rows if row["Date"] > proposal["decision_date"]]
        result = adapter.replay_hypothesis(payload, chart, future)
        result["frozen_receipt_sha256"] = payload["sha256"]
        result["replay_price_source_sha256"] = hashlib.sha256(data).hexdigest()
    encoded = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        handle.write(encoded)
    print(json.dumps({"output": str(args.output), "status": result.get("status", "locally_frozen"),
                      "trade_authorized": False}))


if __name__ == "__main__":
    main()
