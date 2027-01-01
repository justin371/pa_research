"""Independent NautilusTrader cross-engine verification & multi-stock portfolio backtester.

Provides two research-only verification layers over frozen `AiReplayContract` sets:
1. Per-contract cross-engine parity audit comparing `pa_research_screener.replay_adapter`
   (backtesting.py) against NautilusTrader's independent Rust/Cython `BacktestEngine`.
2. Unified multi-stock portfolio backtest inside a single NautilusTrader `BacktestEngine`
   with real R-based position sizing, max concurrent position & sector caps, realistic
   commission + slippage costs, daily mark-to-market equity vs SPY, and 2,000-iteration
   Bootstrap / Monte Carlo statistical significance checks.

Scope boundary: strictly research-only offline backtesting (`nautilus_trader.backtest`).
Never connects to live venues or brokers, and never spoofs `human_chart_review`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence
import warnings

import numpy as np
import pandas as pd

from pa_research_backtest._fs import sha256_bytes
from pa_research_screener.features import compute_ema
from pa_research_screener.models import AiReplayContract, SCREENER_VERSION
from pa_research_screener.replay_adapter import (
    _first_opportunity,
    replay_ai_contracts,
    validate_ai_contract,
)
from pa_research_screener.universe import get_symbol_sector


def is_nautilus_available() -> bool:
    """Return True if optional `nautilus_trader` dependency is importable."""
    try:
        import nautilus_trader  # noqa: F401
        return True
    except ImportError:
        return False


def _require_nautilus() -> dict[str, Any]:
    """Lazily import NautilusTrader backtest symbols with a clear error if absent."""
    try:
        import nautilus_trader
        from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
        from nautilus_trader.config import LoggingConfig
        from nautilus_trader.model.currencies import USD
        from nautilus_trader.model.data import Bar, BarSpecification, BarType
        from nautilus_trader.model.enums import (
            AccountType,
            AggregationSource,
            BarAggregation,
            OmsType,
            OrderSide,
            PriceType,
            TimeInForce,
        )
        from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
        from nautilus_trader.model.instruments import Equity
        from nautilus_trader.model.objects import Money, Price, Quantity
        from nautilus_trader.trading.strategy import Strategy
    except ImportError as exc:
        raise RuntimeError(
            "nautilus_trader is not installed. Install it for cross-engine verification via: "
            "`pip install --only-binary=:all: nautilus_trader`"
        ) from exc

    return {
        "version": getattr(nautilus_trader, "__version__", "unknown"),
        "BacktestEngine": BacktestEngine,
        "BacktestEngineConfig": BacktestEngineConfig,
        "LoggingConfig": LoggingConfig,
        "USD": USD,
        "Bar": Bar,
        "BarSpecification": BarSpecification,
        "BarType": BarType,
        "AccountType": AccountType,
        "AggregationSource": AggregationSource,
        "BarAggregation": BarAggregation,
        "OmsType": OmsType,
        "OrderSide": OrderSide,
        "PriceType": PriceType,
        "TimeInForce": TimeInForce,
        "InstrumentId": InstrumentId,
        "Symbol": Symbol,
        "Venue": Venue,
        "Equity": Equity,
        "Money": Money,
        "Price": Price,
        "Quantity": Quantity,
        "Strategy": Strategy,
    }


@dataclass(frozen=True)
class NautilusPortfolioConfig:
    """Configuration for unified multi-stock portfolio backtesting in NautilusTrader."""

    initial_cash: float = 100_000.0
    risk_per_trade_pct: float = 0.01
    max_position_pct: float = 0.20
    max_open_positions: int = 5
    max_per_sector: int = 2
    allow_short: bool = True
    commission_bps: float = 2.0
    slippage_bps: float = 5.0
    default_leverage: float = 2.0
    entry_expiry_bars: int = 10
    bar_adaptive_high_low_ordering: bool = True
    respect_gap_skip: bool = True
    benchmark_symbol: str = "SPY"
    bootstrap_iterations: int = 2000
    random_seed: int = 42
    breakeven_at_r: float | None = None
    partial_take_profit_r: float | None = None
    partial_take_profit_frac: float = 0.5
    trail_ema20_after_r: float | None = None
    exit_before_earnings_sessions: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_ts(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts.normalize()


def _utc_ns(ts: pd.Timestamp) -> int:
    norm = _norm_ts(ts).tz_localize("UTC").as_unit("ns")
    return int(norm.value)


def _parse_money_str(value: Any) -> float:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    token = text.split()[0]
    return float(token)


def _build_equity_instrument(
    nt: Mapping[str, Any],
    symbol: str,
    venue: Any,
    *,
    fee_rate: Decimal,
) -> Any:
    return nt["Equity"](
        instrument_id=nt["InstrumentId"](nt["Symbol"](symbol), venue),
        raw_symbol=nt["Symbol"](symbol),
        currency=nt["USD"],
        price_precision=4,
        price_increment=nt["Price"].from_str("0.0001"),
        lot_size=nt["Quantity"].from_int(1),
        ts_event=0,
        ts_init=0,
        maker_fee=fee_rate,
        taker_fee=fee_rate,
    )


def _df_to_nautilus_bars(
    nt: Mapping[str, Any],
    df: pd.DataFrame,
    bar_type: Any,
) -> list[Any]:
    Bar = nt["Bar"]
    Price = nt["Price"]
    Quantity = nt["Quantity"]
    bars: list[Any] = []
    opens = df["Open"].to_numpy(dtype=float)
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    vols = df["Volume"].to_numpy(dtype=float) if "Volume" in df.columns else np.full(len(df), 1_000_000.0)
    dates = df.index
    for i in range(len(df)):
        o, h, l, c, v = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i]), float(vols[i])
        if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(l) and math.isfinite(c)):
            continue
        # Ensure strict OHLC validity for NautilusTrader's Cython Bar invariants
        hi = max(o, h, l, c)
        lo = min(o, h, l, c)
        if lo <= 0.0:
            continue
        qty_int = max(1, int(round(v))) if math.isfinite(v) and v > 0 else 1
        ts_ns = _utc_ns(dates[i])
        bars.append(
            Bar(
                bar_type,
                Price(round(o, 4), 4),
                Price(round(hi, 4), 4),
                Price(round(lo, 4), 4),
                Price(round(c, 4), 4),
                Quantity.from_int(qty_int),
                ts_ns,
                ts_ns,
            )
        )
    return bars


def _classify_nautilus_exit(
    contract: AiReplayContract,
    exit_price: float,
    *,
    time_exit_triggered: bool,
    end_of_data: bool,
) -> str:
    if time_exit_triggered:
        return "time_exit"
    tol = 1e-3
    if contract.direction == "long":
        if exit_price >= contract.target_price - tol:
            return "target"
        if exit_price <= contract.structural_stop + tol:
            return "stop"
    else:
        if exit_price <= contract.target_price + tol:
            return "target"
        if exit_price >= contract.structural_stop - tol:
            return "stop"
    return "data_end" if end_of_data else "other"


def replay_contract_in_nautilus(
    contract: AiReplayContract,
    symbol_bars: pd.DataFrame,
    *,
    commission: float = 0.0,
    cash: float = 1_000_000.0,
    respect_gap_skip: bool = True,
    bar_adaptive_high_low_ordering: bool = True,
) -> dict[str, Any]:
    """Replay a single pre-entry frozen `AiReplayContract` in NautilusTrader."""
    validate_ai_contract(contract)
    nt = _require_nautilus()

    base = {
        "sample_id": contract.sample_id,
        "symbol": contract.symbol,
        "decision_date": contract.decision_date,
        "direction": contract.direction,
        "primary_pattern": contract.primary_pattern,
        "order_branch": contract.order_branch,
        "nautilus_version": nt["version"],
        "nautilus_fill_status": "no-fill",
        "nautilus_entry_date": None,
        "nautilus_entry_price": None,
        "nautilus_exit_date": None,
        "nautilus_exit_price": None,
        "nautilus_exit_reason": "unfilled",
        "nautilus_realized_R": None,
        "nautilus_net_pnl": None,
        "nautilus_bars_held": None,
    }

    if symbol_bars is None or symbol_bars.empty:
        base["nautilus_exit_reason"] = "missing_bars"
        return base

    df = symbol_bars.copy()
    df.index = pd.DatetimeIndex([_norm_ts(idx) for idx in df.index])
    df = df.sort_index()
    decision_ts = _norm_ts(contract.decision_date)
    if decision_ts not in df.index:
        base["nautilus_exit_reason"] = "missing_decision_bar"
        return base

    # Check gap-skip pre-check when parity mode requests honoring `gap_policy='skip'`
    opp = _first_opportunity(df, contract, decision_ts)
    if opp is None:
        base["nautilus_fill_status"] = "no-fill"
        base["nautilus_exit_reason"] = "trigger_not_reached"
        return base
    if respect_gap_skip and contract.gap_policy == "skip" and bool(opp["gap_through"]):
        base["nautilus_fill_status"] = "opening-skip"
        base["nautilus_exit_reason"] = "opening_gap_skip"
        return base

    # Slice a tight causal+post window for speed (~2-5ms per contract)
    dec_pos = int(df.index.get_loc(decision_ts))
    opp_ts = _norm_ts(opp["date"])
    opp_pos = int(df.index.get_loc(opp_ts))
    win_start = max(0, dec_pos - 1)
    win_end = min(len(df), opp_pos + contract.max_hold_bars + 6)
    window_df = df.iloc[win_start:win_end]

    venue = nt["Venue"]("XNAS")
    fee_rate = Decimal(str(round(float(commission), 6)))
    inst = _build_equity_instrument(nt, contract.symbol, venue, fee_rate=fee_rate)
    bar_type = nt["BarType"](
        inst.id,
        nt["BarSpecification"](1, nt["BarAggregation"].DAY, nt["PriceType"].LAST),
        nt["AggregationSource"].EXTERNAL,
    )
    bars = _df_to_nautilus_bars(nt, window_df, bar_type)
    if not bars:
        base["nautilus_exit_reason"] = "no_valid_bars"
        return base

    last_bar_ts = bars[-1].ts_event
    dec_ns = _utc_ns(decision_ts)
    entry_side = nt["OrderSide"].BUY if contract.direction == "long" else nt["OrderSide"].SELL
    exit_side = nt["OrderSide"].SELL if contract.direction == "long" else nt["OrderSide"].BUY
    ref_entry = (
        float(contract.entry_trigger)
        if contract.entry_trigger is not None
        else float(df.loc[decision_ts, "Close"])
    )
    qty_int = max(1, int(math.floor((cash * 0.10) / max(ref_entry, 0.01))))
    StrategyBase = nt["Strategy"]
    Price = nt["Price"]
    Quantity = nt["Quantity"]
    TimeInForce = nt["TimeInForce"]

    state: dict[str, Any] = {
        "entry_cid": None,
        "entry_bar_idx": None,
        "bar_count": 0,
        "exit_submitted": False,
        "time_exit_triggered": False,
        "closed_end_of_data": False,
    }

    class _SingleContractStrategy(StrategyBase):
        def on_start(self) -> None:
            self.subscribe_bars(bar_type)

        def on_bar(self, bar: Any) -> None:
            idx = state["bar_count"]
            state["bar_count"] += 1

            # Submit entry order at decision_date close
            if state["entry_cid"] is None and bar.ts_event == dec_ns:
                qty = Quantity.from_int(qty_int)
                if contract.order_branch == "stop_confirmation":
                    order = self.order_factory.stop_market(
                        instrument_id=inst.id,
                        order_side=entry_side,
                        quantity=qty,
                        trigger_price=Price(round(float(contract.entry_trigger), 4), 4),
                        time_in_force=TimeInForce.GTC,
                    )
                elif contract.order_branch == "limit_retest":
                    order = self.order_factory.limit(
                        instrument_id=inst.id,
                        order_side=entry_side,
                        quantity=qty,
                        price=Price(round(float(contract.entry_trigger), 4), 4),
                        time_in_force=TimeInForce.GTC,
                    )
                else:
                    order = self.order_factory.market(
                        instrument_id=inst.id,
                        order_side=entry_side,
                        quantity=qty,
                        time_in_force=TimeInForce.GTC,
                    )
                state["entry_cid"] = order.client_order_id
                self.submit_order(order)
                return

            # Time-stop check on subsequent bars while position is open
            if not self.portfolio.is_flat(inst.id):
                if state["entry_bar_idx"] is None:
                    state["entry_bar_idx"] = idx
                held = idx - int(state["entry_bar_idx"])
                if held >= contract.max_hold_bars and not state["time_exit_triggered"]:
                    state["time_exit_triggered"] = True
                    self.cancel_all_orders(inst.id)
                    self.close_all_positions(inst.id)
                    return
                if bar.ts_event == last_bar_ts:
                    state["closed_end_of_data"] = True
                    self.cancel_all_orders(inst.id)
                    self.close_all_positions(inst.id)

        def on_order_filled(self, event: Any) -> None:
            if event.client_order_id == state["entry_cid"] and not state["exit_submitted"]:
                state["exit_submitted"] = True
                state["entry_bar_idx"] = state["bar_count"]
                tp = self.order_factory.limit(
                    instrument_id=inst.id,
                    order_side=exit_side,
                    quantity=event.last_qty,
                    price=Price(round(float(contract.target_price), 4), 4),
                    time_in_force=TimeInForce.GTC,
                    reduce_only=True,
                )
                sl = self.order_factory.stop_market(
                    instrument_id=inst.id,
                    order_side=exit_side,
                    quantity=event.last_qty,
                    trigger_price=Price(round(float(contract.structural_stop), 4), 4),
                    time_in_force=TimeInForce.GTC,
                    reduce_only=True,
                )
                self.submit_order(tp)
                self.submit_order(sl)
            elif state["exit_submitted"]:
                self.cancel_all_orders(inst.id)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        engine = nt["BacktestEngine"](
            config=nt["BacktestEngineConfig"](
                logging=nt["LoggingConfig"](bypass_logging=True)
            )
        )
        engine.add_venue(
            venue=venue,
            oms_type=nt["OmsType"].NETTING,
            account_type=nt["AccountType"].MARGIN,
            base_currency=nt["USD"],
            starting_balances=[nt["Money"](cash, nt["USD"])],
            default_leverage=Decimal("2.0"),
            bar_execution=True,
            bar_adaptive_high_low_ordering=bar_adaptive_high_low_ordering,
            reject_stop_orders=False,
        )
        engine.add_instrument(inst)
        engine.add_data(bars)
        engine.add_strategy(_SingleContractStrategy())
        engine.run()
        pos_df = engine.trader.generate_positions_report()
        engine.dispose()

    if pos_df is None or pos_df.empty:
        return base

    rec = pos_df.iloc[0]
    entry_px = float(rec["avg_px_open"])
    entry_dt = _norm_ts(rec["ts_opened"])
    is_closed = rec.get("ts_closed") is not None and not pd.isna(rec.get("ts_closed"))
    exit_px = float(rec["avg_px_close"]) if is_closed and not pd.isna(rec["avg_px_close"]) else float(window_df["Close"].iloc[-1])
    exit_dt = _norm_ts(rec["ts_closed"]) if is_closed else _norm_ts(window_df.index[-1])
    net_pnl = _parse_money_str(rec.get("realized_pnl"))
    peak_qty = float(rec.get("peak_qty", qty_int))

    risk = (
        entry_px - contract.structural_stop
        if contract.direction == "long"
        else contract.structural_stop - entry_px
    )
    realized_r = round(net_pnl / (risk * peak_qty), 4) if risk > 1e-8 and peak_qty > 0 else None
    exit_reason = _classify_nautilus_exit(
        contract,
        exit_px,
        time_exit_triggered=bool(state["time_exit_triggered"]),
        end_of_data=bool(state["closed_end_of_data"] or not is_closed),
    )

    try:
        e_idx = int(window_df.index.get_loc(entry_dt))
        x_idx = int(window_df.index.get_loc(exit_dt))
        bars_held = max(0, x_idx - e_idx)
    except Exception:
        bars_held = None

    base.update(
        {
            "nautilus_fill_status": "filled",
            "nautilus_entry_date": entry_dt.strftime("%Y-%m-%d"),
            "nautilus_entry_price": round(entry_px, 4),
            "nautilus_exit_date": exit_dt.strftime("%Y-%m-%d"),
            "nautilus_exit_price": round(exit_px, 4),
            "nautilus_exit_reason": exit_reason,
            "nautilus_realized_R": realized_r,
            "nautilus_net_pnl": round(net_pnl, 4),
            "nautilus_bars_held": bars_held,
        }
    )
    return base


def verify_contracts_with_nautilus(
    contracts: Sequence[AiReplayContract],
    universe: Mapping[str, pd.DataFrame],
    *,
    backtesting_results: Sequence[Mapping[str, Any]] | None = None,
    commission: float = 0.0,
    respect_gap_skip: bool = True,
) -> dict[str, Any]:
    """Cross-verify every frozen contract in NautilusTrader and reconcile against backtesting.py."""
    bt_rows = (
        list(backtesting_results)
        if backtesting_results is not None
        else replay_ai_contracts(contracts, universe, commission=commission)
    )
    bt_by_id = {str(r["sample_id"]): dict(r) for r in bt_rows}

    audit_rows: list[dict[str, Any]] = []
    for contract in contracts:
        nt_row = replay_contract_in_nautilus(
            contract,
            universe.get(contract.symbol, pd.DataFrame()),
            commission=commission,
            respect_gap_skip=respect_gap_skip,
        )
        bt = bt_by_id.get(contract.sample_id, {})

        bt_fill = str(bt.get("fill_status", "missing"))
        nt_fill = str(nt_row["nautilus_fill_status"])
        bt_ambig = str(bt.get("ambiguous_intrabar", "no"))
        bt_entry = bt.get("entry_price")
        nt_entry = nt_row["nautilus_entry_price"]
        bt_exit = bt.get("exit_price")
        nt_exit = nt_row["nautilus_exit_price"]
        bt_r = bt.get("realized_R")
        nt_r = nt_row["nautilus_realized_R"]

        entry_diff_bps = None
        if bt_entry is not None and nt_entry is not None and float(bt_entry) > 0:
            entry_diff_bps = round(abs(float(nt_entry) - float(bt_entry)) / float(bt_entry) * 10_000.0, 2)

        exit_diff_bps = None
        if bt_exit is not None and nt_exit is not None and float(bt_exit) > 0:
            exit_diff_bps = round(abs(float(nt_exit) - float(bt_exit)) / float(bt_exit) * 10_000.0, 2)

        abs_r_diff = None
        if bt_r is not None and nt_r is not None:
            abs_r_diff = round(abs(float(nt_r) - float(bt_r)), 4)

        divergence_reason = "aligned"
        if bt_fill != nt_fill:
            if bt_fill == "opening-skip" or nt_fill == "opening-skip":
                divergence_reason = "gap_policy_difference"
            else:
                divergence_reason = "fill_status_mismatch"
        elif bt_fill == "filled":
            if bt_ambig == "yes":
                divergence_reason = "bt_excluded_ambiguous_intrabar"
            elif str(bt.get("exit_reason")) != str(nt_row["nautilus_exit_reason"]):
                if "time_exit" in {str(bt.get("exit_reason")), str(nt_row["nautilus_exit_reason"])}:
                    divergence_reason = "time_exit_timing_difference"
                else:
                    divergence_reason = "exit_reason_difference"
            elif abs_r_diff is not None and abs_r_diff > 0.05:
                divergence_reason = "fill_or_slippage_delta"

        audit_rows.append(
            {
                "sample_id": contract.sample_id,
                "symbol": contract.symbol,
                "decision_date": contract.decision_date,
                "direction": contract.direction,
                "primary_pattern": contract.primary_pattern,
                "order_branch": contract.order_branch,
                "bt_fill_status": bt_fill,
                "nt_fill_status": nt_fill,
                "bt_ambiguous_intrabar": bt_ambig,
                "bt_entry_date": bt.get("entry_date"),
                "nt_entry_date": nt_row["nautilus_entry_date"],
                "bt_entry_price": bt_entry,
                "nt_entry_price": nt_entry,
                "entry_diff_bps": entry_diff_bps,
                "bt_exit_reason": bt.get("exit_reason"),
                "nt_exit_reason": nt_row["nautilus_exit_reason"],
                "bt_exit_price": bt_exit,
                "nt_exit_price": nt_exit,
                "exit_diff_bps": exit_diff_bps,
                "bt_realized_R": bt_r,
                "nt_realized_R": nt_r,
                "abs_r_diff": abs_r_diff,
                "divergence_reason": divergence_reason,
            }
        )

    total = len(audit_rows)
    fill_agree = sum(1 for r in audit_rows if r["bt_fill_status"] == r["nt_fill_status"])
    both_filled = [r for r in audit_rows if r["bt_fill_status"] == "filled" and r["nt_fill_status"] == "filled"]
    comparable = [
        r
        for r in both_filled
        if r["bt_ambiguous_intrabar"] != "yes"
        and r["bt_realized_R"] is not None
        and r["nt_realized_R"] is not None
    ]
    exit_agree = sum(1 for r in comparable if r["bt_exit_reason"] == r["nt_exit_reason"])
    entry_diffs = [float(r["entry_diff_bps"]) for r in comparable if r["entry_diff_bps"] is not None]
    exit_diffs = [float(r["exit_diff_bps"]) for r in comparable if r["exit_diff_bps"] is not None]
    r_diffs = [float(r["abs_r_diff"]) for r in comparable if r["abs_r_diff"] is not None]
    bt_rs = [float(r["bt_realized_R"]) for r in comparable]
    nt_rs = [float(r["nt_realized_R"]) for r in comparable]

    r_corr = None
    if len(bt_rs) >= 3 and np.std(bt_rs) > 1e-9 and np.std(nt_rs) > 1e-9:
        r_corr = round(float(np.corrcoef(bt_rs, nt_rs)[0, 1]), 4)

    divergence_counts: dict[str, int] = {}
    for r in audit_rows:
        k = str(r["divergence_reason"])
        divergence_counts[k] = divergence_counts.get(k, 0) + 1

    parity_summary = {
        "nautilus_version": _require_nautilus()["version"],
        "total_contracts": total,
        "fill_agreement_count": fill_agree,
        "fill_agreement_pct": round(fill_agree / total * 100.0, 2) if total else None,
        "both_filled_count": len(both_filled),
        "comparable_non_ambiguous_count": len(comparable),
        "exit_reason_agreement_pct": round(exit_agree / len(comparable) * 100.0, 2) if comparable else None,
        "median_abs_entry_diff_bps": round(float(np.median(entry_diffs)), 2) if entry_diffs else None,
        "max_abs_entry_diff_bps": round(float(np.max(entry_diffs)), 2) if entry_diffs else None,
        "median_abs_exit_diff_bps": round(float(np.median(exit_diffs)), 2) if exit_diffs else None,
        "mean_abs_r_diff": round(float(np.mean(r_diffs)), 4) if r_diffs else None,
        "median_abs_r_diff": round(float(np.median(r_diffs)), 4) if r_diffs else None,
        "realized_r_correlation": r_corr,
        "backtesting_comparable_total_R": round(float(np.sum(bt_rs)), 4) if bt_rs else 0.0,
        "nautilus_comparable_total_R": round(float(np.sum(nt_rs)), 4) if nt_rs else 0.0,
        "backtesting_comparable_win_rate_pct": (
            round(sum(1 for x in bt_rs if x > 0) / len(bt_rs) * 100.0, 2) if bt_rs else None
        ),
        "nautilus_comparable_win_rate_pct": (
            round(sum(1 for x in nt_rs if x > 0) / len(nt_rs) * 100.0, 2) if nt_rs else None
        ),
        "divergence_breakdown": divergence_counts,
    }
    return {
        "audit_rows": audit_rows,
        "summary": parity_summary,
    }


def compute_bootstrap_and_monte_carlo(
    r_values: Sequence[float],
    trade_return_pcts: Sequence[float],
    *,
    iterations: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute non-parametric Bootstrap 95% CIs and Monte Carlo drawdown risk."""
    r_arr = np.asarray([float(x) for x in r_values if x is not None and math.isfinite(float(x))], dtype=float)
    ret_arr = np.asarray(
        [float(x) for x in trade_return_pcts if x is not None and math.isfinite(float(x))],
        dtype=float,
    )
    n = len(r_arr)
    if n < 3:
        return {
            "sample_size": n,
            "iterations": iterations,
            "note": "Insufficient completed trades (n < 3) for bootstrap significance.",
            "mean_R_ci95": None,
            "p_value_mean_R_le_zero": None,
            "win_rate_pct_ci95": None,
            "profit_factor_ci95": None,
            "mc_median_max_dd_pct": None,
            "mc_p95_max_dd_pct": None,
            "mc_p99_max_dd_pct": None,
            "mc_prob_dd_gt_15pct": None,
        }

    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(iterations, n))
    boot = r_arr[idx]
    boot_means = boot.mean(axis=1)
    boot_wr = (boot > 0).mean(axis=1) * 100.0
    pos_sums = np.where(boot > 0, boot, 0.0).sum(axis=1)
    neg_sums = np.abs(np.where(boot < 0, boot, 0.0).sum(axis=1))
    valid_pf = pos_sums[neg_sums > 1e-9] / neg_sums[neg_sums > 1e-9]

    p_val = float(np.mean(boot_means <= 0.0))

    # Monte Carlo trade-order permutation on percentage portfolio returns
    mc_dds = np.empty(iterations, dtype=float)
    m = len(ret_arr)
    if m >= 2:
        for i in range(iterations):
            perm = rng.permutation(ret_arr)
            eq = np.cumprod(1.0 + perm)
            peaks = np.maximum.accumulate(np.concatenate(([1.0], eq)))[1:]
            dds = (peaks - eq) / np.maximum(peaks, 1e-9)
            mc_dds[i] = float(np.max(dds) * 100.0)
    else:
        mc_dds.fill(0.0)

    return {
        "sample_size": n,
        "iterations": iterations,
        "mean_R_point": round(float(r_arr.mean()), 4),
        "mean_R_ci95": [
            round(float(np.percentile(boot_means, 2.5)), 4),
            round(float(np.percentile(boot_means, 97.5)), 4),
        ],
        "p_value_mean_R_le_zero": round(p_val, 4),
        "statistically_positive_95pct": bool(float(np.percentile(boot_means, 2.5)) > 0.0),
        "win_rate_pct_ci95": [
            round(float(np.percentile(boot_wr, 2.5)), 2),
            round(float(np.percentile(boot_wr, 97.5)), 2),
        ],
        "profit_factor_ci95": (
            [
                round(float(np.percentile(valid_pf, 2.5)), 3),
                round(float(np.percentile(valid_pf, 97.5)), 3),
            ]
            if len(valid_pf) >= 20
            else None
        ),
        "mc_median_max_dd_pct": round(float(np.median(mc_dds)), 2),
        "mc_p95_max_dd_pct": round(float(np.percentile(mc_dds, 95.0)), 2),
        "mc_p99_max_dd_pct": round(float(np.percentile(mc_dds, 99.0)), 2),
        "mc_prob_dd_gt_15pct": round(float(np.mean(mc_dds > 15.0) * 100.0), 2),
    }


def _compute_equity_metrics(
    equity_df: pd.DataFrame,
    benchmark_bars: pd.DataFrame | None,
) -> dict[str, Any]:
    """Compute institutional portfolio metrics (CAGR, Sharpe, Sortino, Calmar, MaxDD, Alpha/Beta vs SPY)."""
    if equity_df.empty or len(equity_df) < 2:
        return {
            "trading_days": len(equity_df),
            "total_return_pct": 0.0,
            "cagr_pct": None,
            "annualized_volatility_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "calmar_ratio": None,
            "max_drawdown_pct": 0.0,
            "max_drawdown_duration_days": 0,
            "benchmark_symbol": None,
            "benchmark_total_return_pct": None,
            "benchmark_cagr_pct": None,
            "benchmark_sharpe_ratio": None,
            "benchmark_max_drawdown_pct": None,
            "excess_return_pct": None,
            "beta_vs_benchmark": None,
            "alpha_annualized_pct": None,
        }

    eq = equity_df["equity"].to_numpy(dtype=float)
    rets = pd.Series(eq, index=equity_df.index).pct_change().dropna()
    n_days = len(rets)
    years = max(n_days / 252.0, 1.0 / 252.0)
    total_ret = (eq[-1] / eq[0]) - 1.0
    cagr = ((eq[-1] / eq[0]) ** (1.0 / years) - 1.0) if eq[-1] > 0 and eq[0] > 0 else -1.0

    vol_ann = float(rets.std(ddof=1) * math.sqrt(252.0)) if len(rets) > 1 else 0.0
    mean_ann = float(rets.mean() * 252.0) if len(rets) > 0 else 0.0
    sharpe = (mean_ann / vol_ann) if vol_ann > 1e-12 else None

    downside = rets[rets < 0.0]
    down_std = float(np.sqrt(np.mean(np.square(downside.to_numpy(dtype=float)))) * math.sqrt(252.0)) if len(downside) > 0 else 0.0
    sortino = (mean_ann / down_std) if down_std > 1e-12 else None

    peaks = np.maximum.accumulate(eq)
    dd_series = (peaks - eq) / np.maximum(peaks, 1e-9)
    max_dd = float(np.max(dd_series))
    calmar = (cagr / max_dd) if max_dd > 1e-9 else None

    # Max drawdown duration in trading days
    cur_dur = 0
    max_dur = 0
    for d in dd_series:
        if d > 1e-9:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0

    out: dict[str, Any] = {
        "trading_days": int(len(equity_df)),
        "start_date": equity_df.index[0].strftime("%Y-%m-%d"),
        "end_date": equity_df.index[-1].strftime("%Y-%m-%d"),
        "start_equity_usd": round(float(eq[0]), 2),
        "end_equity_usd": round(float(eq[-1]), 2),
        "total_return_pct": round(total_ret * 100.0, 2),
        "cagr_pct": round(cagr * 100.0, 2),
        "annualized_volatility_pct": round(vol_ann * 100.0, 2),
        "sharpe_ratio": round(sharpe, 3) if sharpe is not None else None,
        "sortino_ratio": round(sortino, 3) if sortino is not None else None,
        "calmar_ratio": round(calmar, 3) if calmar is not None else None,
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "max_drawdown_duration_days": int(max_dur),
        "benchmark_total_return_pct": None,
        "benchmark_cagr_pct": None,
        "benchmark_sharpe_ratio": None,
        "benchmark_max_drawdown_pct": None,
        "excess_return_pct": None,
        "beta_vs_benchmark": None,
        "alpha_annualized_pct": None,
    }

    if benchmark_bars is not None and not benchmark_bars.empty:
        bm = benchmark_bars.copy()
        bm.index = pd.DatetimeIndex([_norm_ts(i) for i in bm.index])
        bm = bm.sort_index()
        aligned_bm = bm["Close"].reindex(equity_df.index).ffill().dropna()
        if len(aligned_bm) >= 2:
            bm_arr = aligned_bm.to_numpy(dtype=float)
            bm_ret_total = (bm_arr[-1] / bm_arr[0]) - 1.0
            bm_years = max((len(bm_arr) - 1) / 252.0, 1.0 / 252.0)
            bm_cagr = (bm_arr[-1] / bm_arr[0]) ** (1.0 / bm_years) - 1.0
            bm_rets = aligned_bm.pct_change().dropna()
            bm_vol = float(bm_rets.std(ddof=1) * math.sqrt(252.0)) if len(bm_rets) > 1 else 0.0
            bm_sharpe = (float(bm_rets.mean() * 252.0) / bm_vol) if bm_vol > 1e-12 else None
            bm_peaks = np.maximum.accumulate(bm_arr)
            bm_mdd = float(np.max((bm_peaks - bm_arr) / np.maximum(bm_peaks, 1e-9)))

            joint = pd.concat([rets.rename("strat"), bm_rets.rename("bm")], axis=1).dropna()
            beta = None
            alpha_ann = None
            if len(joint) >= 5 and float(joint["bm"].var()) > 1e-12:
                cov = float(joint["strat"].cov(joint["bm"]))
                beta = cov / float(joint["bm"].var())
                alpha_daily = float(joint["strat"].mean()) - beta * float(joint["bm"].mean())
                alpha_ann = alpha_daily * 252.0

            out.update(
                {
                    "benchmark_total_return_pct": round(bm_ret_total * 100.0, 2),
                    "benchmark_cagr_pct": round(bm_cagr * 100.0, 2),
                    "benchmark_sharpe_ratio": round(bm_sharpe, 3) if bm_sharpe is not None else None,
                    "benchmark_max_drawdown_pct": round(bm_mdd * 100.0, 2),
                    "excess_return_pct": round((total_ret - bm_ret_total) * 100.0, 2),
                    "beta_vs_benchmark": round(beta, 3) if beta is not None else None,
                    "alpha_annualized_pct": round(alpha_ann * 100.0, 2) if alpha_ann is not None else None,
                }
            )
    return out


def run_nautilus_portfolio_backtest(
    contracts: Sequence[AiReplayContract],
    universe: Mapping[str, pd.DataFrame],
    *,
    config: NautilusPortfolioConfig | None = None,
    earnings_dates_by_symbol: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Run a unified multi-stock portfolio backtest inside one NautilusTrader BacktestEngine."""
    cfg = config or NautilusPortfolioConfig()
    nt = _require_nautilus()

    # Filter contracts that exist in universe and match direction/gap policy
    eligible_contracts: list[AiReplayContract] = []
    skipped_counts = {
        "short_disabled": 0,
        "missing_bars": 0,
        "opening_gap_skip": 0,
        "slot_cap": 0,
        "sector_cap": 0,
        "duplicate_symbol": 0,
        "zero_qty": 0,
    }

    norm_universe: dict[str, pd.DataFrame] = {}
    for sym, raw_df in universe.items():
        if raw_df is None or raw_df.empty:
            continue
        df = raw_df.copy()
        df.index = pd.DatetimeIndex([_norm_ts(i) for i in df.index])
        norm_universe[sym.upper()] = df.sort_index()

    for contract in contracts:
        validate_ai_contract(contract)
        sym = contract.symbol.upper()
        if not cfg.allow_short and contract.direction == "short":
            skipped_counts["short_disabled"] += 1
            continue
        df = norm_universe.get(sym)
        if df is None or _norm_ts(contract.decision_date) not in df.index:
            skipped_counts["missing_bars"] += 1
            continue
        if cfg.respect_gap_skip and contract.gap_policy == "skip":
            opp = _first_opportunity(df, contract, _norm_ts(contract.decision_date))
            if opp is not None and bool(opp["gap_through"]):
                skipped_counts["opening_gap_skip"] += 1
                continue
        eligible_contracts.append(contract)

    traded_symbols = sorted({c.symbol.upper() for c in eligible_contracts})
    if not traded_symbols:
        empty_eq = pd.DataFrame(columns=["equity", "cash_balance", "unrealized_pnl", "open_positions"])
        return {
            "config": cfg.to_dict(),
            "nautilus_version": nt["version"],
            "portfolio_metrics": _compute_equity_metrics(empty_eq, norm_universe.get(cfg.benchmark_symbol)),
            "trade_summary": {"executed_trades": 0, "skipped_counts": skipped_counts},
            "bootstrap_monte_carlo": compute_bootstrap_and_monte_carlo([], [], iterations=cfg.bootstrap_iterations, seed=cfg.random_seed),
            "by_primary_pattern": {},
            "by_direction": {},
            "monthly_returns_pct": {},
            "positions": [],
            "equity_curve": empty_eq,
        }

    # Build date range covering earliest decision_date through latest bar
    min_dec = min(_norm_ts(c.decision_date) for c in eligible_contracts)
    max_dt = max(norm_universe[s].index[-1] for s in traded_symbols)
    all_dates = sorted(
        {
            dt
            for s in traded_symbols
            for dt in norm_universe[s].index
            if min_dec <= dt <= max_dt
        }
    )

    # Index contracts by (symbol, decision_ns), preserving highest-confidence priority
    contracts_by_date_sym: dict[tuple[str, int], list[AiReplayContract]] = {}
    for c in sorted(eligible_contracts, key=lambda item: (-float(item.confidence), item.sample_id)):
        key = (c.symbol.upper(), _utc_ns(_norm_ts(c.decision_date)))
        contracts_by_date_sym.setdefault(key, []).append(c)

    venue = nt["Venue"]("XNAS")
    total_fee_rate = Decimal(str(round((cfg.commission_bps + cfg.slippage_bps) / 10_000.0, 6)))
    instruments: dict[str, Any] = {}
    bar_types: dict[str, Any] = {}
    all_bars: list[Any] = []
    close_lookup: dict[str, dict[int, float]] = {}
    ema20_lookup: dict[str, dict[int, float]] = {}
    earnings_ts_by_sym: dict[str, list[pd.Timestamp]] = {}

    if earnings_dates_by_symbol:
        for esym, edates in earnings_dates_by_symbol.items():
            parsed = sorted({_norm_ts(d) for d in edates if str(d).strip()})
            if parsed:
                earnings_ts_by_sym[esym.strip().upper()] = parsed

    for sym in traded_symbols:
        inst = _build_equity_instrument(nt, sym, venue, fee_rate=total_fee_rate)
        bt = nt["BarType"](
            inst.id,
            nt["BarSpecification"](1, nt["BarAggregation"].DAY, nt["PriceType"].LAST),
            nt["AggregationSource"].EXTERNAL,
        )
        instruments[sym] = inst
        bar_types[sym] = bt
        full_df = norm_universe[sym]
        if cfg.trail_ema20_after_r is not None:
            ema20_vals = compute_ema(full_df["Close"].to_numpy(dtype=float), 20)
            ema20_lookup[sym] = {
                _utc_ns(dt): float(val) for dt, val in zip(full_df.index, ema20_vals)
            }
        sub_df = full_df.loc[full_df.index >= min_dec]
        all_bars.extend(_df_to_nautilus_bars(nt, sub_df, bt))
        close_lookup[sym] = {
            _utc_ns(dt): float(px) for dt, px in zip(sub_df.index, sub_df["Close"].to_numpy(dtype=float))
        }

    # Interleave all multi-stock daily bars strictly chronologically
    all_bars.sort(key=lambda b: (b.ts_event, str(b.bar_type.instrument_id)))
    last_ts_ns = all_bars[-1].ts_event if all_bars else 0

    StrategyBase = nt["Strategy"]
    OrderSide = nt["OrderSide"]
    Price = nt["Price"]
    Quantity = nt["Quantity"]
    TimeInForce = nt["TimeInForce"]
    USD = nt["USD"]

    # Mutable strategy bookkeeping (read after engine.run())
    active_pending: dict[str, dict[str, Any]] = {}  # sym -> {contract, entry_cid, submitted_bar_count}
    active_open: dict[str, dict[str, Any]] = {}  # sym -> {contract, entry_px, qty, direction, risk_per_unit, bars_held, entry_equity, exit_submitted}
    cid_to_sym_role: dict[Any, tuple[str, str]] = {}  # client_order_id -> (sym, "entry"|"exit")
    completed_trades: list[dict[str, Any]] = []
    daily_snapshots: dict[int, dict[str, Any]] = {}
    sym_bar_counts: dict[str, int] = {s: 0 for s in traded_symbols}
    last_seen_close: dict[str, float] = {}

    class _MultiStockPaStrategy(StrategyBase):
        def on_start(self) -> None:
            for bt in bar_types.values():
                self.subscribe_bars(bt)

        def _current_account_equity(self) -> float:
            acct = self.portfolio.account(venue)
            realized_bal = float(acct.balance_total(USD).as_double()) if acct is not None else cfg.initial_cash
            unreal = 0.0
            for s, info in active_open.items():
                px = last_seen_close.get(s, info["entry_px"])
                rem_qty = info.get("remaining_qty", info["qty"])
                diff = (px - info["entry_px"]) if info["direction"] == "long" else (info["entry_px"] - px)
                unreal += diff * rem_qty
            return realized_bal + unreal

        def _record_mtm(self, ts_ns: int) -> None:
            acct = self.portfolio.account(venue)
            realized_bal = float(acct.balance_total(USD).as_double()) if acct is not None else cfg.initial_cash
            unreal = 0.0
            for s, info in active_open.items():
                px = last_seen_close.get(s, info["entry_px"])
                rem_qty = info.get("remaining_qty", info["qty"])
                diff = (px - info["entry_px"]) if info["direction"] == "long" else (info["entry_px"] - px)
                unreal += diff * rem_qty
            daily_snapshots[ts_ns] = {
                "equity": realized_bal + unreal,
                "cash_balance": realized_bal,
                "unrealized_pnl": unreal,
                "open_positions": len(active_open),
            }

        def _resubmit_protective_exits(self, sym: str, inst: Any, info: dict[str, Any], stop_px: float) -> None:
            contract: AiReplayContract = info["contract"]
            rem_int = int(round(info.get("remaining_qty", info["qty"])))
            if rem_int < 1:
                return
            self.cancel_all_orders(inst.id)
            exit_side = OrderSide.SELL if contract.direction == "long" else OrderSide.BUY
            qty_obj = Quantity.from_int(rem_int)
            tp = self.order_factory.limit(
                instrument_id=inst.id,
                order_side=exit_side,
                quantity=qty_obj,
                price=Price(round(float(contract.target_price), 4), 4),
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
            sl = self.order_factory.stop_market(
                instrument_id=inst.id,
                order_side=exit_side,
                quantity=qty_obj,
                trigger_price=Price(round(float(stop_px), 4), 4),
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
            cid_to_sym_role[tp.client_order_id] = (sym, "exit")
            cid_to_sym_role[sl.client_order_id] = (sym, "exit")
            self.submit_order(tp)
            self.submit_order(sl)
            info["current_stop_px"] = float(stop_px)

        def on_bar(self, bar: Any) -> None:
            sym = bar.bar_type.instrument_id.symbol.value
            inst = instruments[sym]
            bar_close = float(bar.close.as_double())
            bar_high = float(bar.high.as_double())
            bar_low = float(bar.low.as_double())
            last_seen_close[sym] = bar_close
            sym_bar_counts[sym] += 1
            cur_idx = sym_bar_counts[sym]

            # 1. Manage existing open position (earnings guard, EMA20 trail, breakeven, time-stop, data end)
            if sym in active_open:
                info = active_open[sym]
                info["bars_held"] += 1
                contract = info["contract"]
                risk_unit = max(float(info["risk_per_unit"]), 1e-8)
                fav_move = (
                    (bar_high - info["entry_px"])
                    if info["direction"] == "long"
                    else (info["entry_px"] - bar_low)
                )
                fav_r = fav_move / risk_unit
                info["max_fav_r"] = max(float(info.get("max_fav_r", 0.0)), fav_r)

                closing_now = False
                if (
                    cfg.exit_before_earnings_sessions is not None
                    and cfg.exit_before_earnings_sessions > 0
                    and sym in earnings_ts_by_sym
                    and not info.get("time_closing")
                ):
                    cur_dt = pd.Timestamp(bar.ts_event, tz="UTC").tz_localize(None).normalize()
                    max_cal_days = max(1, int(cfg.exit_before_earnings_sessions) * 2)
                    for edt in earnings_ts_by_sym[sym]:
                        delta_days = (edt - cur_dt).days
                        if 0 <= delta_days <= max_cal_days:
                            info["time_closing"] = True
                            info["exit_reason_hint"] = "earnings_exit"
                            self.cancel_all_orders(inst.id)
                            self.close_all_positions(inst.id)
                            closing_now = True
                            break

                if (
                    not closing_now
                    and cfg.trail_ema20_after_r is not None
                    and not info.get("time_closing")
                ):
                    if info["max_fav_r"] >= cfg.trail_ema20_after_r:
                        info["trail_armed"] = True
                    if info.get("trail_armed"):
                        ema20_val = ema20_lookup.get(sym, {}).get(bar.ts_event)
                        if ema20_val is not None:
                            crossed_ema = (
                                (bar_close < ema20_val)
                                if info["direction"] == "long"
                                else (bar_close > ema20_val)
                            )
                            if crossed_ema:
                                info["time_closing"] = True
                                info["exit_reason_hint"] = "ema20_trail_exit"
                                self.cancel_all_orders(inst.id)
                                self.close_all_positions(inst.id)
                                closing_now = True

                if (
                    not closing_now
                    and cfg.breakeven_at_r is not None
                    and not info.get("breakeven_moved")
                    and not info.get("time_closing")
                    and info["max_fav_r"] >= cfg.breakeven_at_r
                ):
                    # Strictly causal: tighten resting stop to entry price at bar close for subsequent bars.
                    info["breakeven_moved"] = True
                    self._resubmit_protective_exits(sym, inst, info, info["entry_px"])

                if not closing_now and info["bars_held"] >= contract.max_hold_bars and not info.get("time_closing"):
                    info["time_closing"] = True
                    info["exit_reason_hint"] = "time_exit"
                    self.cancel_all_orders(inst.id)
                    self.close_all_positions(inst.id)
                elif not closing_now and bar.ts_event == last_ts_ns and not info.get("time_closing"):
                    info["time_closing"] = True
                    info["exit_reason_hint"] = "data_end"
                    self.cancel_all_orders(inst.id)
                    self.close_all_positions(inst.id)

            # 2. Expire stale pending entry orders so slots don't lock up forever
            if sym in active_pending:
                pinfo = active_pending[sym]
                if (cur_idx - pinfo["submitted_bar_idx"]) >= cfg.entry_expiry_bars:
                    self.cancel_all_orders(inst.id)
                    active_pending.pop(sym, None)

            # 3. Check for new signals generated on this symbol's decision_date
            day_sigs = contracts_by_date_sym.get((sym, bar.ts_event))
            if day_sigs:
                contract = day_sigs[0]
                if sym in active_open or sym in active_pending:
                    skipped_counts["duplicate_symbol"] += 1
                else:
                    # Enforce real multi-stock slot cap & sector cap
                    in_flight = set(active_open.keys()) | set(active_pending.keys())
                    sector = get_symbol_sector(sym)
                    sector_count = sum(1 for s in in_flight if get_symbol_sector(s) == sector)
                    if len(in_flight) >= cfg.max_open_positions:
                        skipped_counts["slot_cap"] += 1
                    elif sector != "Unknown" and sector_count >= cfg.max_per_sector:
                        skipped_counts["sector_cap"] += 1
                    else:
                        eq = max(self._current_account_equity(), 1.0)
                        ref_px = (
                            float(contract.entry_trigger)
                            if contract.entry_trigger is not None
                            else float(bar.close.as_double())
                        )
                        risk_per_share = abs(ref_px - float(contract.structural_stop))
                        if risk_per_share <= 1e-6 or ref_px <= 1e-6:
                            skipped_counts["zero_qty"] += 1
                        else:
                            risk_budget = eq * cfg.risk_per_trade_pct
                            max_notional = eq * cfg.max_position_pct
                            qty_risk = math.floor(risk_budget / risk_per_share)
                            qty_notional = math.floor(max_notional / ref_px)
                            qty_int = int(min(qty_risk, qty_notional))
                            if qty_int < 1:
                                skipped_counts["zero_qty"] += 1
                            else:
                                side = OrderSide.BUY if contract.direction == "long" else OrderSide.SELL
                                qty_obj = Quantity.from_int(qty_int)
                                if contract.order_branch == "stop_confirmation":
                                    order = self.order_factory.stop_market(
                                        instrument_id=inst.id,
                                        order_side=side,
                                        quantity=qty_obj,
                                        trigger_price=Price(round(float(contract.entry_trigger), 4), 4),
                                        time_in_force=TimeInForce.GTC,
                                    )
                                elif contract.order_branch == "limit_retest":
                                    order = self.order_factory.limit(
                                        instrument_id=inst.id,
                                        order_side=side,
                                        quantity=qty_obj,
                                        price=Price(round(float(contract.entry_trigger), 4), 4),
                                        time_in_force=TimeInForce.GTC,
                                    )
                                else:
                                    order = self.order_factory.market(
                                        instrument_id=inst.id,
                                        order_side=side,
                                        quantity=qty_obj,
                                        time_in_force=TimeInForce.GTC,
                                    )
                                cid_to_sym_role[order.client_order_id] = (sym, "entry")
                                active_pending[sym] = {
                                    "contract": contract,
                                    "entry_cid": order.client_order_id,
                                    "submitted_bar_idx": cur_idx,
                                    "entry_equity": eq,
                                }
                                self.submit_order(order)

            self._record_mtm(bar.ts_event)

        def on_order_filled(self, event: Any) -> None:
            meta = cid_to_sym_role.get(event.client_order_id)
            if meta is None:
                # Could be a close_all_positions market order
                sym = event.instrument_id.symbol.value
                if sym in active_open:
                    self._finalize_exit(sym, event)
                return
            sym, role = meta
            inst = instruments[sym]
            if role == "entry":
                pinfo = active_pending.pop(sym, None)
                if pinfo is None:
                    return
                contract: AiReplayContract = pinfo["contract"]
                entry_px = float(event.last_px.as_double())
                qty = float(event.last_qty.as_double())
                risk_unit = (
                    entry_px - contract.structural_stop
                    if contract.direction == "long"
                    else contract.structural_stop - entry_px
                )
                active_open[sym] = {
                    "contract": contract,
                    "entry_px": entry_px,
                    "entry_ts": event.ts_event,
                    "qty": qty,
                    "remaining_qty": qty,
                    "direction": contract.direction,
                    "risk_per_unit": risk_unit,
                    "bars_held": 0,
                    "entry_equity": pinfo["entry_equity"],
                    "entry_comm": float(event.commission.as_double()) if event.commission is not None else 0.0,
                    "partial_gross_pnl": 0.0,
                    "partial_comm": 0.0,
                    "partial_filled": False,
                    "breakeven_moved": False,
                    "trail_armed": False,
                    "max_fav_r": 0.0,
                    "current_stop_px": float(contract.structural_stop),
                    "exit_reason_hint": None,
                }
                exit_side = OrderSide.SELL if contract.direction == "long" else OrderSide.BUY
                qty_total = int(round(qty))
                use_partial = (
                    cfg.partial_take_profit_r is not None
                    and cfg.partial_take_profit_r > 0
                    and 0.0 < cfg.partial_take_profit_frac < 1.0
                    and qty_total >= 2
                    and risk_unit > 1e-6
                )
                if use_partial:
                    tp1_px = (
                        entry_px + cfg.partial_take_profit_r * risk_unit
                        if contract.direction == "long"
                        else max(0.01, entry_px - cfg.partial_take_profit_r * risk_unit)
                    )
                    tp1_before_full = (
                        (tp1_px < float(contract.target_price) - 1e-4)
                        if contract.direction == "long"
                        else (tp1_px > float(contract.target_price) + 1e-4)
                    )
                    use_partial = tp1_before_full

                if use_partial:
                    qty_tp1 = max(1, min(qty_total - 1, int(round(qty_total * cfg.partial_take_profit_frac))))
                    qty_tp2 = qty_total - qty_tp1
                    tp1 = self.order_factory.limit(
                        instrument_id=inst.id,
                        order_side=exit_side,
                        quantity=Quantity.from_int(qty_tp1),
                        price=Price(round(float(tp1_px), 4), 4),
                        time_in_force=TimeInForce.GTC,
                        reduce_only=True,
                    )
                    tp2 = self.order_factory.limit(
                        instrument_id=inst.id,
                        order_side=exit_side,
                        quantity=Quantity.from_int(qty_tp2),
                        price=Price(round(float(contract.target_price), 4), 4),
                        time_in_force=TimeInForce.GTC,
                        reduce_only=True,
                    )
                    sl = self.order_factory.stop_market(
                        instrument_id=inst.id,
                        order_side=exit_side,
                        quantity=event.last_qty,
                        trigger_price=Price(round(float(contract.structural_stop), 4), 4),
                        time_in_force=TimeInForce.GTC,
                        reduce_only=True,
                    )
                    cid_to_sym_role[tp1.client_order_id] = (sym, "partial_tp")
                    cid_to_sym_role[tp2.client_order_id] = (sym, "exit")
                    cid_to_sym_role[sl.client_order_id] = (sym, "exit")
                    self.submit_order(tp1)
                    self.submit_order(tp2)
                    self.submit_order(sl)
                else:
                    tp = self.order_factory.limit(
                        instrument_id=inst.id,
                        order_side=exit_side,
                        quantity=event.last_qty,
                        price=Price(round(float(contract.target_price), 4), 4),
                        time_in_force=TimeInForce.GTC,
                        reduce_only=True,
                    )
                    sl = self.order_factory.stop_market(
                        instrument_id=inst.id,
                        order_side=exit_side,
                        quantity=event.last_qty,
                        trigger_price=Price(round(float(contract.structural_stop), 4), 4),
                        time_in_force=TimeInForce.GTC,
                        reduce_only=True,
                    )
                    cid_to_sym_role[tp.client_order_id] = (sym, "exit")
                    cid_to_sym_role[sl.client_order_id] = (sym, "exit")
                    self.submit_order(tp)
                    self.submit_order(sl)
            elif role == "partial_tp":
                info = active_open.get(sym)
                if info is not None:
                    p_qty = float(event.last_qty.as_double())
                    p_px = float(event.last_px.as_double())
                    p_comm = float(event.commission.as_double()) if event.commission is not None else 0.0
                    p_gross = (
                        (p_px - info["entry_px"]) * p_qty
                        if info["direction"] == "long"
                        else (info["entry_px"] - p_px) * p_qty
                    )
                    info["partial_gross_pnl"] += p_gross
                    info["partial_comm"] += p_comm
                    info["partial_filled"] = True
                    info["remaining_qty"] = max(0.0, info["remaining_qty"] - p_qty)
                    if info["remaining_qty"] <= 1e-6:
                        self._finalize_exit(sym, event, final_leg_already_counted=True)
                        self.cancel_all_orders(inst.id)
                    else:
                        new_stop = info["current_stop_px"]
                        if cfg.breakeven_at_r is not None and (
                            cfg.partial_take_profit_r is not None
                            and cfg.partial_take_profit_r >= cfg.breakeven_at_r
                        ):
                            new_stop = info["entry_px"]
                            info["breakeven_moved"] = True
                        self._resubmit_protective_exits(sym, inst, info, new_stop)
            elif role == "exit":
                if sym in active_open:
                    self._finalize_exit(sym, event)
                    self.cancel_all_orders(inst.id)

        def _finalize_exit(
            self, sym: str, event: Any, *, final_leg_already_counted: bool = False
        ) -> None:
            info = active_open.pop(sym, None)
            if info is None:
                return
            contract: AiReplayContract = info["contract"]
            entry_px = info["entry_px"]
            exit_px = float(event.last_px.as_double())
            total_qty = info["qty"]
            if final_leg_already_counted:
                final_gross = 0.0
                exit_comm = 0.0
            else:
                rem_qty = info.get("remaining_qty", total_qty)
                exit_comm = float(event.commission.as_double()) if event.commission is not None else 0.0
                final_gross = (
                    (exit_px - entry_px) * rem_qty
                    if contract.direction == "long"
                    else (entry_px - exit_px) * rem_qty
                )
            total_comm = info["entry_comm"] + info.get("partial_comm", 0.0) + exit_comm
            gross_pnl = info.get("partial_gross_pnl", 0.0) + final_gross
            net_pnl = gross_pnl - total_comm
            risk_usd = info["risk_per_unit"] * total_qty
            realized_r = round(net_pnl / risk_usd, 4) if risk_usd > 1e-8 else None
            ret_on_eq = net_pnl / max(info["entry_equity"], 1.0)
            if info.get("exit_reason_hint"):
                exit_reason = str(info["exit_reason_hint"])
            elif info.get("breakeven_moved") and abs(exit_px - entry_px) <= max(1e-3, abs(entry_px) * 0.004):
                exit_reason = "breakeven_stop"
            else:
                exit_reason = _classify_nautilus_exit(
                    contract,
                    exit_px,
                    time_exit_triggered=False,
                    end_of_data=(event.ts_event == last_ts_ns),
                )
            if info.get("partial_filled") and not exit_reason.startswith("partial_"):
                exit_reason = f"partial_tp_then_{exit_reason}"
            completed_trades.append(
                {
                    "sample_id": contract.sample_id,
                    "symbol": sym,
                    "sector": get_symbol_sector(sym),
                    "decision_date": contract.decision_date,
                    "entry_date": pd.Timestamp(info["entry_ts"], tz="UTC").tz_localize(None).strftime("%Y-%m-%d"),
                    "exit_date": pd.Timestamp(event.ts_event, tz="UTC").tz_localize(None).strftime("%Y-%m-%d"),
                    "direction": contract.direction,
                    "primary_pattern": contract.primary_pattern,
                    "order_branch": contract.order_branch,
                    "qty": int(round(total_qty)),
                    "entry_price": round(entry_px, 4),
                    "exit_price": round(exit_px, 4),
                    "structural_stop": round(contract.structural_stop, 4),
                    "target_price": round(contract.target_price, 4),
                    "exit_reason": exit_reason,
                    "bars_held": int(info["bars_held"]),
                    "gross_pnl_usd": round(gross_pnl, 2),
                    "commission_and_slippage_usd": round(total_comm, 2),
                    "net_pnl_usd": round(net_pnl, 2),
                    "realized_R": realized_r,
                    "portfolio_return_pct": round(ret_on_eq * 100.0, 4),
                }
            )

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        engine = nt["BacktestEngine"](
            config=nt["BacktestEngineConfig"](
                logging=nt["LoggingConfig"](bypass_logging=True)
            )
        )
        engine.add_venue(
            venue=venue,
            oms_type=nt["OmsType"].NETTING,
            account_type=nt["AccountType"].MARGIN,
            base_currency=USD,
            starting_balances=[nt["Money"](cfg.initial_cash, USD)],
            default_leverage=Decimal(str(cfg.default_leverage)),
            bar_execution=True,
            bar_adaptive_high_low_ordering=cfg.bar_adaptive_high_low_ordering,
            reject_stop_orders=False,
        )
        for inst in instruments.values():
            engine.add_instrument(inst)
        engine.add_data(all_bars)
        engine.add_strategy(_MultiStockPaStrategy())
        engine.run()
        nt_positions_df = engine.trader.generate_positions_report()
        nt_account_df = engine.trader.generate_account_report(venue)
        engine.dispose()

    # Build clean daily equity curve DataFrame
    eq_rows = []
    for ts_ns in sorted(daily_snapshots.keys()):
        dt = pd.Timestamp(ts_ns, tz="UTC").tz_localize(None).normalize()
        snap = daily_snapshots[ts_ns]
        eq_rows.append({"date": dt, **snap})
    equity_df = pd.DataFrame(eq_rows).set_index("date") if eq_rows else pd.DataFrame(
        columns=["equity", "cash_balance", "unrealized_pnl", "open_positions"]
    )
    if not equity_df.empty and cfg.benchmark_symbol.upper() in norm_universe:
        bm_close = norm_universe[cfg.benchmark_symbol.upper()]["Close"].reindex(equity_df.index).ffill()
        if not bm_close.dropna().empty:
            first_bm = float(bm_close.dropna().iloc[0])
            equity_df["benchmark_equity"] = (bm_close / first_bm) * cfg.initial_cash

    bm_bars = norm_universe.get(cfg.benchmark_symbol.upper())
    portfolio_metrics = _compute_equity_metrics(equity_df, bm_bars)
    portfolio_metrics["benchmark_symbol"] = cfg.benchmark_symbol.upper() if bm_bars is not None else None
    if not equity_df.empty:
        portfolio_metrics["avg_concurrent_positions"] = round(float(equity_df["open_positions"].mean()), 2)
        portfolio_metrics["max_concurrent_positions"] = int(equity_df["open_positions"].max())
        portfolio_metrics["pct_days_invested"] = round(float((equity_df["open_positions"] > 0).mean() * 100.0), 2)
    else:
        portfolio_metrics["avg_concurrent_positions"] = 0.0
        portfolio_metrics["max_concurrent_positions"] = 0
        portfolio_metrics["pct_days_invested"] = 0.0

    # Monthly returns breakdown
    monthly_returns: dict[str, float] = {}
    if not equity_df.empty and len(equity_df) >= 2:
        m_eq = equity_df["equity"].resample("ME").last().dropna()
        if len(m_eq) >= 1:
            prev = cfg.initial_cash
            for dt, val in m_eq.items():
                monthly_returns[dt.strftime("%Y-%m")] = round(((float(val) / prev) - 1.0) * 100.0, 2)
                prev = float(val)

    # Trade-level summary & stratification
    r_vals = [float(t["realized_R"]) for t in completed_trades if t["realized_R"] is not None]
    ret_fracs = [float(t["portfolio_return_pct"]) / 100.0 for t in completed_trades]
    wins = sum(1 for t in completed_trades if t["net_pnl_usd"] > 0)
    losses = sum(1 for t in completed_trades if t["net_pnl_usd"] < 0)
    gross_win_usd = sum(t["net_pnl_usd"] for t in completed_trades if t["net_pnl_usd"] > 0)
    gross_loss_usd = abs(sum(t["net_pnl_usd"] for t in completed_trades if t["net_pnl_usd"] < 0))
    pf_usd = round(gross_win_usd / gross_loss_usd, 3) if gross_loss_usd > 1e-9 else None

    def _strat_trades(field: str) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for t in completed_trades:
            groups.setdefault(str(t.get(field) or "unknown"), []).append(t)
        res: dict[str, Any] = {}
        for k, rows in sorted(groups.items()):
            rs = [float(x["realized_R"]) for x in rows if x["realized_R"] is not None]
            w = sum(1 for x in rows if x["net_pnl_usd"] > 0)
            gw = sum(x["net_pnl_usd"] for x in rows if x["net_pnl_usd"] > 0)
            gl = abs(sum(x["net_pnl_usd"] for x in rows if x["net_pnl_usd"] < 0))
            res[k] = {
                "trades": len(rows),
                "wins": w,
                "win_rate_pct": round(w / len(rows) * 100.0, 2) if rows else None,
                "avg_realized_R": round(float(np.mean(rs)), 4) if rs else None,
                "total_realized_R": round(float(np.sum(rs)), 4) if rs else 0.0,
                "total_net_pnl_usd": round(sum(x["net_pnl_usd"] for x in rows), 2),
                "profit_factor_usd": round(gw / gl, 3) if gl > 1e-9 else None,
            }
        return res

    nt_end_balance = None
    if nt_account_df is not None and not nt_account_df.empty and "total" in nt_account_df.columns:
        nt_end_balance = round(float(nt_account_df["total"].iloc[-1]), 2)

    trade_summary = {
        "input_contracts": len(contracts),
        "eligible_contracts": len(eligible_contracts),
        "executed_trades": len(completed_trades),
        "nautilus_positions_report_rows": int(len(nt_positions_df)) if nt_positions_df is not None else 0,
        "nautilus_final_account_balance_usd": nt_end_balance,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(wins / len(completed_trades) * 100.0, 2) if completed_trades else None,
        "avg_realized_R": round(float(np.mean(r_vals)), 4) if r_vals else None,
        "total_realized_R": round(float(np.sum(r_vals)), 4) if r_vals else 0.0,
        "total_net_pnl_usd": round(sum(t["net_pnl_usd"] for t in completed_trades), 2),
        "total_commission_and_slippage_usd": round(sum(t["commission_and_slippage_usd"] for t in completed_trades), 2),
        "profit_factor_usd": pf_usd,
        "avg_bars_held": round(float(np.mean([t["bars_held"] for t in completed_trades])), 2) if completed_trades else None,
        "skipped_counts": skipped_counts,
    }

    boot_mc = compute_bootstrap_and_monte_carlo(
        r_vals,
        ret_fracs,
        iterations=cfg.bootstrap_iterations,
        seed=cfg.random_seed,
    )

    return {
        "screener_version": SCREENER_VERSION,
        "nautilus_version": nt["version"],
        "provenance_scope": "research_only / nautilus_trader_cross_engine_verification / not_live_execution",
        "config": cfg.to_dict(),
        "portfolio_metrics": portfolio_metrics,
        "trade_summary": trade_summary,
        "bootstrap_monte_carlo": boot_mc,
        "by_primary_pattern": _strat_trades("primary_pattern"),
        "by_direction": _strat_trades("direction"),
        "monthly_returns_pct": monthly_returns,
        "positions": completed_trades,
        "equity_curve": equity_df,
    }


def run_nautilus_walk_forward(
    contracts: Sequence[AiReplayContract],
    universe: Mapping[str, pd.DataFrame],
    *,
    config: NautilusPortfolioConfig | None = None,
    n_folds: int = 4,
    earnings_dates_by_symbol: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Evaluate out-of-sample stability across sequential chronological walk-forward folds."""
    cfg = config or NautilusPortfolioConfig()
    folds_requested = max(2, int(n_folds))
    ordered = sorted(contracts, key=lambda c: (c.decision_date, c.sample_id))
    unique_dates = sorted({_norm_ts(c.decision_date) for c in ordered})
    if len(unique_dates) < folds_requested:
        folds_requested = max(1, len(unique_dates))

    fold_reports: list[dict[str, Any]] = []
    if unique_dates:
        date_chunks = np.array_split(np.array(unique_dates, dtype=object), folds_requested)
        for idx, chunk in enumerate(date_chunks, start=1):
            if len(chunk) == 0:
                continue
            start_dt = pd.Timestamp(chunk[0])
            end_dt = pd.Timestamp(chunk[-1])
            fold_contracts = [
                c
                for c in ordered
                if start_dt <= _norm_ts(c.decision_date) <= end_dt
            ]
            if not fold_contracts:
                continue
            fold_out = run_nautilus_portfolio_backtest(
                fold_contracts,
                universe,
                config=cfg,
                earnings_dates_by_symbol=earnings_dates_by_symbol,
            )
            pm = fold_out["portfolio_metrics"]
            ts = fold_out["trade_summary"]
            fold_reports.append(
                {
                    "fold": idx,
                    "signal_start_date": start_dt.strftime("%Y-%m-%d"),
                    "signal_end_date": end_dt.strftime("%Y-%m-%d"),
                    "input_contracts": len(fold_contracts),
                    "executed_trades": ts.get("executed_trades", 0),
                    "win_rate_pct": ts.get("win_rate_pct"),
                    "avg_realized_R": ts.get("avg_realized_R"),
                    "profit_factor_usd": ts.get("profit_factor_usd"),
                    "total_return_pct": pm.get("total_return_pct"),
                    "benchmark_return_pct": pm.get("benchmark_total_return_pct"),
                    "sharpe_ratio": pm.get("sharpe_ratio"),
                    "max_drawdown_pct": pm.get("max_drawdown_pct"),
                }
            )

    rets = [f["total_return_pct"] for f in fold_reports if f.get("total_return_pct") is not None]
    sharpes = [f["sharpe_ratio"] for f in fold_reports if f.get("sharpe_ratio") is not None]
    dds = [f["max_drawdown_pct"] for f in fold_reports if f.get("max_drawdown_pct") is not None]
    pos_folds = sum(1 for r in rets if float(r) > 0)
    compounded = 1.0
    for r in rets:
        compounded *= 1.0 + float(r) / 100.0

    return {
        "n_folds": len(fold_reports),
        "positive_folds": pos_folds,
        "positive_fold_rate_pct": round(pos_folds / len(rets) * 100.0, 2) if rets else None,
        "compounded_oos_return_pct": round((compounded - 1.0) * 100.0, 2) if rets else None,
        "median_fold_return_pct": round(float(np.median(rets)), 2) if rets else None,
        "median_fold_sharpe": round(float(np.median(sharpes)), 3) if sharpes else None,
        "worst_fold_max_dd_pct": round(float(np.max(dds)), 2) if dds else None,
        "folds": fold_reports,
    }


def render_nautilus_tearsheet_png(
    portfolio_output: Mapping[str, Any],
    output_path: str | Path,
    *,
    walk_forward_output: Mapping[str, Any] | None = None,
) -> Path:
    """Render a 4-panel visual performance tearsheet PNG (Equity vs SPY, Drawdown, Monthly Heatmap, R-Dist)."""
    import matplotlib  # noqa: PLC0415

    matplotlib.use("Agg")
    import matplotlib.dates as mdates  # noqa: PLC0415
    import matplotlib.pyplot as plt  # noqa: PLC0415

    dest = Path(output_path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    eq_df = portfolio_output.get("equity_curve")
    pm = portfolio_output.get("portfolio_metrics") or {}
    ts = portfolio_output.get("trade_summary") or {}
    positions = list(portfolio_output.get("positions") or [])
    monthly = dict(portfolio_output.get("monthly_returns_pct") or {})
    bm_sym = str(pm.get("benchmark_symbol") or "SPY")

    fig, axes = plt.subplots(2, 2, figsize=(15, 9.5), dpi=130)
    fig.patch.set_facecolor("#ffffff")
    fig.suptitle(
        (
            f"NautilusTrader PA Portfolio Tearsheet | Return: {pm.get('total_return_pct', 'n/a')}% "
            f"(vs {bm_sym}: {pm.get('benchmark_total_return_pct', 'n/a')}%) | "
            f"Sharpe: {pm.get('sharpe_ratio', 'n/a')} | Max DD: {pm.get('max_drawdown_pct', 'n/a')}% | "
            f"Trades: {ts.get('executed_trades', 0)}"
        ),
        fontsize=11.5,
        fontweight="bold",
        y=0.98,
    )

    # Panel 1: Equity Curve vs Benchmark
    ax1 = axes[0, 0]
    if isinstance(eq_df, pd.DataFrame) and not eq_df.empty and "equity" in eq_df.columns:
        dates = pd.to_datetime(eq_df.index)
        ax1.plot(dates, eq_df["equity"].to_numpy(dtype=float), color="#1b6ca8", linewidth=1.8, label="PA Portfolio")
        if "benchmark_equity" in eq_df.columns and eq_df["benchmark_equity"].notna().any():
            ax1.plot(
                dates,
                eq_df["benchmark_equity"].to_numpy(dtype=float),
                color="#888888",
                linewidth=1.3,
                linestyle="--",
                label=f"{bm_sym} Buy & Hold",
            )
        ax1.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
        ax1.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
        ax1.legend(loc="upper left", fontsize=8.5, frameon=True)
        ax1.grid(True, alpha=0.25)
    else:
        ax1.text(0.5, 0.5, "No equity curve data", ha="center", va="center", transform=ax1.transAxes)
    ax1.set_title("Cumulative Equity Curve (USD)", fontsize=10, fontweight="bold")
    ax1.set_ylabel("Equity ($)")

    # Panel 2: Underwater Drawdown Curve
    ax2 = axes[0, 1]
    if isinstance(eq_df, pd.DataFrame) and not eq_df.empty and "equity" in eq_df.columns:
        dates = pd.to_datetime(eq_df.index)
        eq_s = eq_df["equity"].astype(float)
        dd_pct = ((eq_s / eq_s.cummax()) - 1.0) * 100.0
        ax2.fill_between(dates, dd_pct, 0.0, color="#d9534f", alpha=0.35, label="PA Drawdown")
        ax2.plot(dates, dd_pct, color="#c9302c", linewidth=1.2)
        if "benchmark_equity" in eq_df.columns and eq_df["benchmark_equity"].notna().any():
            bm_s = eq_df["benchmark_equity"].astype(float)
            bm_dd = ((bm_s / bm_s.cummax()) - 1.0) * 100.0
            ax2.plot(dates, bm_dd, color="#666666", linewidth=1.1, linestyle="--", label=f"{bm_sym} DD")
        ax2.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
        ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
        ax2.legend(loc="lower left", fontsize=8.5, frameon=True)
        ax2.grid(True, alpha=0.25)
    else:
        ax2.text(0.5, 0.5, "No drawdown data", ha="center", va="center", transform=ax2.transAxes)
    ax2.set_title("Underwater Drawdown (%)", fontsize=10, fontweight="bold")
    ax2.set_ylabel("Drawdown (%)")

    # Panel 3: Monthly Returns Heatmap
    ax3 = axes[1, 0]
    if monthly:
        parsed_ym: dict[tuple[int, int], float] = {}
        years_set: set[int] = set()
        for ym, val in monthly.items():
            parts = str(ym).split("-")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                yr, mo = int(parts[0]), int(parts[1])
                parsed_ym[(yr, mo)] = float(val)
                years_set.add(yr)
        years = sorted(years_set)
        if years:
            grid = np.full((len(years), 12), np.nan, dtype=float)
            for r_i, yr in enumerate(years):
                for c_i in range(12):
                    if (yr, c_i + 1) in parsed_ym:
                        grid[r_i, c_i] = parsed_ym[(yr, c_i + 1)]
            vmax = max(5.0, float(np.nanmax(np.abs(grid)))) if np.isfinite(grid).any() else 5.0
            masked = np.ma.masked_invalid(grid)
            cmap = plt.cm.RdYlGn.copy()
            cmap.set_bad(color="#f4f4f4")
            ax3.imshow(masked, cmap=cmap, vmin=-vmax, vmax=vmax, aspect="auto")
            ax3.set_xticks(range(12))
            ax3.set_xticklabels(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], fontsize=8)
            ax3.set_yticks(range(len(years)))
            ax3.set_yticklabels([str(y) for y in years], fontsize=8.5)
            for r_i in range(len(years)):
                for c_i in range(12):
                    v = grid[r_i, c_i]
                    if np.isfinite(v):
                        ax3.text(c_i, r_i, f"{v:+.1f}", ha="center", va="center", fontsize=7.2, color="#111111")
        else:
            ax3.text(0.5, 0.5, "No monthly returns", ha="center", va="center", transform=ax3.transAxes)
    else:
        ax3.text(0.5, 0.5, "No monthly returns", ha="center", va="center", transform=ax3.transAxes)
    ax3.set_title("Monthly Returns Heatmap (%)", fontsize=10, fontweight="bold")

    # Panel 4: Realized-R Distribution + Summary Box
    ax4 = axes[1, 1]
    r_vals = [float(p["realized_R"]) for p in positions if p.get("realized_R") is not None]
    if r_vals:
        bins = min(24, max(8, int(math.sqrt(len(r_vals)) * 2)))
        ax4.hist(r_vals, bins=bins, color="#2e8b57", alpha=0.72, edgecolor="#1c5636")
        mean_r = float(np.mean(r_vals))
        ax4.axvline(0.0, color="#333333", linestyle="--", linewidth=1.1)
        ax4.axvline(mean_r, color="#c9302c", linestyle="-", linewidth=1.4, label=f"Mean R = {mean_r:+.3f}R")
        ax4.legend(loc="upper right", fontsize=8.5)
        ax4.grid(True, alpha=0.25)
    else:
        ax4.text(0.5, 0.5, "No executed trades", ha="center", va="center", transform=ax4.transAxes)
    summary_lines = [
        f"Win Rate: {ts.get('win_rate_pct', 'n/a')}% | PF: {ts.get('profit_factor_usd', 'n/a')}",
        f"Total R: {ts.get('total_realized_R', 'n/a')}R | Avg Hold: {ts.get('avg_bars_held', 'n/a')}d",
        f"Calmar: {pm.get('calmar_ratio', 'n/a')} | Alpha: {pm.get('alpha_annualized_pct', 'n/a')}%",
    ]
    if walk_forward_output and walk_forward_output.get("n_folds"):
        summary_lines.append(
            f"WF OOS: {walk_forward_output.get('positive_folds')}/{walk_forward_output.get('n_folds')} pos folds "
            f"(Med Sharpe {walk_forward_output.get('median_fold_sharpe')})"
        )
    ax4.text(
        0.02,
        0.96,
        "\n".join(summary_lines),
        transform=ax4.transAxes,
        va="top",
        ha="left",
        fontsize=8,
        bbox={"boxstyle": "round,pad=0.35", "facecolor": "#f8f9fa", "edgecolor": "#cccccc", "alpha": 0.9},
    )
    ax4.set_title("Trade Realized-R Distribution", fontsize=10, fontweight="bold")
    ax4.set_xlabel("Realized R (net of commission & slippage)")
    ax4.set_ylabel("Trades")

    fig.tight_layout(rect=(0, 0.01, 1, 0.95))
    fig.savefig(dest, dpi=130)
    plt.close(fig)
    return dest


def render_nautilus_verification_markdown(
    parity_summary: Mapping[str, Any] | None,
    portfolio_output: Mapping[str, Any],
    *,
    walk_forward_output: Mapping[str, Any] | None = None,
    tearsheet_filename: str | None = None,
) -> str:
    """Render a comprehensive Markdown report covering dual-engine parity and portfolio stats."""
    pm = portfolio_output.get("portfolio_metrics") or {}
    ts = portfolio_output.get("trade_summary") or {}
    bm = portfolio_output.get("bootstrap_monte_carlo") or {}
    cfg = portfolio_output.get("config") or {}

    def _f(v: Any, suffix: str = "") -> str:
        return "n/a" if v is None else f"{v}{suffix}"

    lines = [
        "# NautilusTrader Independent Cross-Engine Verification Report",
        "",
        f"- **Engine**: `nautilus_trader=={portfolio_output.get('nautilus_version', 'unknown')}` (Rust/Cython Event-Driven Matching Engine)",
        f"- **Provenance**: `{portfolio_output.get('provenance_scope', 'research_only')}`",
        f"- **Portfolio Setup**: Initial Cash = `${cfg.get('initial_cash', 100000):,.0f}` | "
        f"Risk/Trade = `{float(cfg.get('risk_per_trade_pct', 0.01))*100:.1f}%` | "
        f"Max Open = `{cfg.get('max_open_positions', 5)}` | Max/Sector = `{cfg.get('max_per_sector', 2)}` | "
        f"Costs = `{cfg.get('commission_bps', 2.0)} bps` comm + `{cfg.get('slippage_bps', 5.0)} bps` slip per side",
        f"- **Trade Management**: Breakeven = `{cfg.get('breakeven_at_r')}` | "
        f"Partial TP = `{cfg.get('partial_take_profit_r')}` (`{cfg.get('partial_take_profit_frac', 0.5)*100:.0f}%`) | "
        f"EMA20 Trail = `{cfg.get('trail_ema20_after_r')}` | "
        f"Earnings Exit Guard = `{cfg.get('exit_before_earnings_sessions')}` sessions",
        "",
    ]
    if tearsheet_filename:
        lines.extend([f"![NautilusTrader Tearsheet]({tearsheet_filename})", ""])

    if parity_summary:
        lines.extend(
            [
                "## 1. Cross-Engine Parity Audit (`backtesting.py` vs `NautilusTrader`)",
                "",
                "| Metric | Value |",
                "| :--- | ---: |",
                f"| Total Frozen Contracts Audited | {parity_summary.get('total_contracts', 0)} |",
                f"| Fill Status Agreement | {_f(parity_summary.get('fill_agreement_pct'), '%')} ({parity_summary.get('fill_agreement_count', 0)}/{parity_summary.get('total_contracts', 0)}) |",
                f"| Comparable Non-Ambiguous Trades | {parity_summary.get('comparable_non_ambiguous_count', 0)} |",
                f"| Exit Reason Agreement (`target`/`stop`/`time_exit`) | {_f(parity_summary.get('exit_reason_agreement_pct'), '%')} |",
                f"| Median Entry Price Diff | {_f(parity_summary.get('median_abs_entry_diff_bps'), ' bps')} |",
                f"| Median Exit Price Diff | {_f(parity_summary.get('median_abs_exit_diff_bps'), ' bps')} |",
                f"| Mean / Median |ΔR| | {_f(parity_summary.get('mean_abs_r_diff'), 'R')} / {_f(parity_summary.get('median_abs_r_diff'), 'R')} |",
                f"| Realized R Correlation | {_f(parity_summary.get('realized_r_correlation'))} |",
                f"| Comparable Total R (`backtesting.py` vs `Nautilus`) | {_f(parity_summary.get('backtesting_comparable_total_R'), 'R')} vs {_f(parity_summary.get('nautilus_comparable_total_R'), 'R')} |",
                f"| Comparable Win Rate (`backtesting.py` vs `Nautilus`) | {_f(parity_summary.get('backtesting_comparable_win_rate_pct'), '%')} vs {_f(parity_summary.get('nautilus_comparable_win_rate_pct'), '%')} |",
                "",
                f"- **Divergence Breakdown**: `{json.dumps(parity_summary.get('divergence_breakdown', {}), ensure_ascii=False)}`",
                "",
            ]
        )

    lines.extend(
        [
            "## 2. Multi-Stock Portfolio Performance vs Benchmark",
            "",
            "| Metric | PA Portfolio (Nautilus) | Benchmark (`" + str(pm.get("benchmark_symbol") or "N/A") + "`) |",
            "| :--- | ---: | ---: |",
            f"| Window | `{pm.get('start_date')}` -> `{pm.get('end_date')}` ({pm.get('trading_days', 0)}d) | Same |",
            f"| Start -> End Equity | `${pm.get('start_equity_usd', 0):,.2f}` -> `${pm.get('end_equity_usd', 0):,.2f}` | — |",
            f"| Total Return | **{_f(pm.get('total_return_pct'), '%')}** | {_f(pm.get('benchmark_total_return_pct'), '%')} |",
            f"| CAGR | **{_f(pm.get('cagr_pct'), '%')}** | {_f(pm.get('benchmark_cagr_pct'), '%')} |",
            f"| Sharpe Ratio | **{_f(pm.get('sharpe_ratio'))}** | {_f(pm.get('benchmark_sharpe_ratio'))} |",
            f"| Sortino / Calmar | {_f(pm.get('sortino_ratio'))} / {_f(pm.get('calmar_ratio'))} | — |",
            f"| Max Drawdown (Duration) | **{_f(pm.get('max_drawdown_pct'), '%')}** ({pm.get('max_drawdown_duration_days', 0)}d) | {_f(pm.get('benchmark_max_drawdown_pct'), '%')} |",
            f"| Annualized Volatility | {_f(pm.get('annualized_volatility_pct'), '%')} | — |",
            f"| Excess Return / Beta / Ann. Alpha | {_f(pm.get('excess_return_pct'), '%')} / {_f(pm.get('beta_vs_benchmark'))} / {_f(pm.get('alpha_annualized_pct'), '%')} | — |",
            f"| Avg / Max Concurrent Positions (% Days Invested) | {_f(pm.get('avg_concurrent_positions'))} / {pm.get('max_concurrent_positions', 0)} ({_f(pm.get('pct_days_invested'), '%')}) | 100% |",
            "",
            "## 3. Executed Trade Summary & Statistical Significance (Bootstrap + Monte Carlo)",
            "",
            f"- **Trades Executed**: `{ts.get('executed_trades', 0)}` (Win Rate: **{_f(ts.get('win_rate_pct'), '%')}**, "
            f"Avg R: **{_f(ts.get('avg_realized_R'), 'R')}**, Total R: **{_f(ts.get('total_realized_R'), 'R')}**, "
            f"PF USD: **{_f(ts.get('profit_factor_usd'))}**, Net PnL: `${ts.get('total_net_pnl_usd', 0):,.2f}`, "
            f"Costs Paid: `${ts.get('total_commission_and_slippage_usd', 0):,.2f}`)",
            f"- **Skipped Signals**: `{json.dumps(ts.get('skipped_counts', {}), ensure_ascii=False)}`",
            f"- **Bootstrap 95% CI ({bm.get('iterations', 2000)} resamples, n={bm.get('sample_size', 0)})**: "
            f"Mean R = `{bm.get('mean_R_ci95')}` (`p(mean_R <= 0) = {_f(bm.get('p_value_mean_R_le_zero'))}`), "
            f"Win Rate = `{bm.get('win_rate_pct_ci95')}`, PF = `{bm.get('profit_factor_ci95')}`",
            f"- **Monte Carlo Shuffled Max Drawdown**: Median = `{_f(bm.get('mc_median_max_dd_pct'), '%')}`, "
            f"95th pct = `{_f(bm.get('mc_p95_max_dd_pct'), '%')}`, 99th pct = `{_f(bm.get('mc_p99_max_dd_pct'), '%')}`, "
            f"P(DD > 15%) = `{_f(bm.get('mc_prob_dd_gt_15pct'), '%')}`",
            "",
            "## 4. Breakdown by Primary Pattern & Direction",
            "",
            "| Group | Trades | Win Rate | Avg R | Total R | Net PnL (USD) | PF (USD) |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for pat, m in (portfolio_output.get("by_primary_pattern") or {}).items():
        lines.append(
            f"| Pattern `{pat}` | {m['trades']} | {_f(m['win_rate_pct'], '%')} | {_f(m['avg_realized_R'], 'R')} | "
            f"{_f(m['total_realized_R'], 'R')} | `${m['total_net_pnl_usd']:,.2f}` | {_f(m['profit_factor_usd'])} |"
        )
    for d, m in (portfolio_output.get("by_direction") or {}).items():
        lines.append(
            f"| Direction `{d}` | {m['trades']} | {_f(m['win_rate_pct'], '%')} | {_f(m['avg_realized_R'], 'R')} | "
            f"{_f(m['total_realized_R'], 'R')} | `${m['total_net_pnl_usd']:,.2f}` | {_f(m['profit_factor_usd'])} |"
        )
    if walk_forward_output and walk_forward_output.get("folds"):
        lines.extend(
            [
                "",
                "## 5. Walk-Forward Out-of-Sample Stability",
                "",
                f"- **Positive Folds**: `{walk_forward_output.get('positive_folds')}/{walk_forward_output.get('n_folds')}` "
                f"(`{_f(walk_forward_output.get('positive_fold_rate_pct'), '%')}`) | "
                f"**Compounded OOS Return**: `{_f(walk_forward_output.get('compounded_oos_return_pct'), '%')}` | "
                f"**Median Fold Sharpe**: `{_f(walk_forward_output.get('median_fold_sharpe'))}` | "
                f"**Worst Fold Max DD**: `{_f(walk_forward_output.get('worst_fold_max_dd_pct'), '%')}`",
                "",
                "| Fold | Signal Window | Trades | Win Rate | Avg R | PF (USD) | Fold Return | Benchmark | Sharpe | Max DD |",
                "| ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for fold in walk_forward_output["folds"]:
            lines.append(
                f"| {fold['fold']} | `{fold['signal_start_date']}` -> `{fold['signal_end_date']}` | "
                f"{fold['executed_trades']} | {_f(fold.get('win_rate_pct'), '%')} | {_f(fold.get('avg_realized_R'), 'R')} | "
                f"{_f(fold.get('profit_factor_usd'))} | {_f(fold.get('total_return_pct'), '%')} | "
                f"{_f(fold.get('benchmark_return_pct'), '%')} | {_f(fold.get('sharpe_ratio'))} | "
                f"{_f(fold.get('max_drawdown_pct'), '%')} |"
            )

    lines.extend(
        [
            "",
            "## Methodological & Survivorship Bias Disclosure",
            "",
            "- **Survivorship Bias**: Active-constituent equity caches (e.g., current US liquid stock lists) exclude delisted/bankrupt tickers; "
            "long-horizon returns can overstate live achievable expectancy until validated on point-in-time constituent histories.",
            "- **Stage 1 vs Stage 2 Scope**: Pure algorithmic contracts reflect Stage 1 quantitative pre-filtering without human/AI chart curation.",
            "- **Research Boundary**: Research-only offline cross-engine validation; does not authorize live trading or connect to execution systems.",
        ]
    )
    return "\n".join(lines) + "\n"


def export_nautilus_verification_bundle(
    output_dir: str | Path,
    *,
    portfolio_output: Mapping[str, Any],
    parity_output: Mapping[str, Any] | None = None,
    walk_forward_output: Mapping[str, Any] | None = None,
    render_tearsheet: bool = True,
) -> dict[str, str]:
    """Write parity audit CSV, portfolio positions/equity CSVs, tearsheet PNG, summary JSON, and Markdown report."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, str] = {}

    parity_summary = None
    if parity_output is not None:
        parity_path = out_root / "nautilus_parity_audit.csv"
        pd.DataFrame(list(parity_output.get("audit_rows") or [])).to_csv(parity_path, index=False)
        artifacts["parity_audit_csv"] = str(parity_path)
        parity_summary = parity_output.get("summary")

    pos_path = out_root / "nautilus_portfolio_positions.csv"
    pos_bytes = pd.DataFrame(list(portfolio_output.get("positions") or [])).to_csv(index=False).encode("utf-8")
    pos_path.write_bytes(pos_bytes)
    artifacts["portfolio_positions_csv"] = str(pos_path)

    eq_path = out_root / "nautilus_portfolio_equity.csv"
    eq_df = portfolio_output.get("equity_curve")
    if isinstance(eq_df, pd.DataFrame):
        eq_df.to_csv(eq_path, index=True)
    else:
        pd.DataFrame().to_csv(eq_path, index=False)
    artifacts["portfolio_equity_csv"] = str(eq_path)

    tearsheet_name: str | None = None
    if render_tearsheet:
        ts_path = render_nautilus_tearsheet_png(
            portfolio_output,
            out_root / "nautilus_tearsheet.png",
            walk_forward_output=walk_forward_output,
        )
        artifacts["tearsheet_png"] = str(ts_path)
        tearsheet_name = ts_path.name

    summary_payload = {
        "screener_version": portfolio_output.get("screener_version", SCREENER_VERSION),
        "nautilus_version": portfolio_output.get("nautilus_version"),
        "provenance_scope": portfolio_output.get("provenance_scope"),
        "parity_summary": parity_summary,
        "config": portfolio_output.get("config"),
        "portfolio_metrics": portfolio_output.get("portfolio_metrics"),
        "trade_summary": portfolio_output.get("trade_summary"),
        "bootstrap_monte_carlo": portfolio_output.get("bootstrap_monte_carlo"),
        "walk_forward": walk_forward_output,
        "by_primary_pattern": portfolio_output.get("by_primary_pattern"),
        "by_direction": portfolio_output.get("by_direction"),
        "monthly_returns_pct": portfolio_output.get("monthly_returns_pct"),
        "positions_file_sha256": sha256_bytes(pos_bytes),
    }
    summary_path = out_root / "nautilus_verification_summary.json"
    summary_path.write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    artifacts["summary_json"] = str(summary_path)

    report_path = out_root / "nautilus_verification_report.md"
    report_path.write_text(
        render_nautilus_verification_markdown(
            parity_summary,
            portfolio_output,
            walk_forward_output=walk_forward_output,
            tearsheet_filename=tearsheet_name,
        ),
        encoding="utf-8",
    )
    artifacts["report_md"] = str(report_path)
    return artifacts
