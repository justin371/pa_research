"""Independent AI/automated replay adapter over backtesting.py.

Strictly separated from legacy human_chart_review contracts in pa_research_backtest:
- Rejects label_source='human_chart_review' so AI results never spoof human provenance.
- Mirrors backtesting.py fill, gap-policy, protective entry-bar, and same-bar SL/TP
  ambiguity exclusion semantics for apples-to-apples evaluation.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
import warnings

import backtesting
from backtesting import Backtest, Strategy
import numpy as np
import pandas as pd

from pa_research_backtest._fs import sha256_bytes
from pa_research_backtest.replay import (
    _INSUFFICIENT_MARGIN_WARNING,
    _PRICE_TOLERANCE,
    _R_TOLERANCE,
    _find_ambiguous_bar,
    _first_obstacle_hit,
    _label_realized_r,
    _space_gate,
)
from pa_research_screener.models import (
    AiReplayContract,
    SCREENER_VERSION,
    SUPPORTED_AI_LABEL_SOURCES,
    SUPPORTED_GAP_POLICIES,
    SUPPORTED_PRIMARY_PATTERNS,
)


class AiReplayValidationError(ValueError):
    """Raised when an AI/automated replay contract violates provenance or geometry."""


_ALLOWED_REPLAY_ORDER_BRANCHES = frozenset(
    {"stop_confirmation", "limit_retest", "market_close"}
)
_ALLOWED_REPLAY_DIRECTIONS = frozenset({"long", "short"})


def _norm_date(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts.normalize()


def validate_ai_contract(
    contract: AiReplayContract,
    *,
    entry_reference: float | None = None,
) -> None:
    errors: list[str] = []
    if not contract.sample_id:
        errors.append("sample_id is required")
    if not contract.symbol:
        errors.append("symbol is required")
    if contract.label_source == "human_chart_review":
        errors.append(
            "AI replay adapter forbids label_source='human_chart_review'; use pa_research_backtest for human contracts"
        )
    elif contract.label_source not in SUPPORTED_AI_LABEL_SOURCES:
        errors.append(f"unsupported AI label_source: {contract.label_source!r}")
    if contract.direction not in _ALLOWED_REPLAY_DIRECTIONS:
        errors.append(f"direction must be long or short, got {contract.direction!r}")
    if contract.primary_pattern not in SUPPORTED_PRIMARY_PATTERNS or contract.primary_pattern == "NONE":
        errors.append(f"unsupported primary_pattern for replay: {contract.primary_pattern!r}")
    if contract.order_branch not in _ALLOWED_REPLAY_ORDER_BRANCHES:
        errors.append(f"unsupported order_branch for replay: {contract.order_branch!r}")
    if contract.order_branch != "market_close" and contract.entry_trigger is None:
        errors.append("entry_trigger is required for stop_confirmation and limit_retest")
    if contract.order_branch == "market_close" and contract.gap_policy != "not_applicable":
        errors.append("market_close requires gap_policy='not_applicable'")
    if contract.order_branch != "market_close" and contract.gap_policy not in (
        set(SUPPORTED_GAP_POLICIES) - {"not_applicable"}
    ):
        errors.append(f"unsupported gap_policy: {contract.gap_policy!r}")
    if contract.max_hold_bars < 1:
        errors.append("max_hold_bars must be >= 1")
    for name, val in (
        ("structural_stop", contract.structural_stop),
        ("first_obstacle", contract.first_obstacle),
        ("target_price", contract.target_price),
    ):
        if not math.isfinite(val) or val <= 0:
            errors.append(f"{name} must be finite and positive")
    if contract.entry_trigger is not None and (
        not math.isfinite(contract.entry_trigger) or contract.entry_trigger <= 0
    ):
        errors.append("entry_trigger must be finite and positive")

    ref = entry_reference if entry_reference is not None else contract.entry_trigger
    if ref is not None and math.isfinite(ref):
        if contract.direction == "long":
            if contract.structural_stop >= ref:
                errors.append("long structural_stop must be below entry")
            if contract.first_obstacle <= ref:
                errors.append("long first_obstacle must be above entry")
            if contract.target_price <= ref:
                errors.append("long target_price must be above entry")
        elif contract.direction == "short":
            if contract.structural_stop <= ref:
                errors.append("short structural_stop must be above entry")
            if contract.first_obstacle >= ref:
                errors.append("short first_obstacle must be below entry")
            if contract.target_price >= ref:
                errors.append("short target_price must be below entry")
    if errors:
        raise AiReplayValidationError(f"{contract.sample_id or '<unknown>'}: " + "; ".join(errors))


def load_ai_replay_contracts(path: str | Path) -> list[AiReplayContract]:
    frame = pd.read_csv(path)
    if frame.empty:
        return []
    frame.columns = [str(c).strip() for c in frame.columns]
    contracts: list[AiReplayContract] = []
    for row in frame.to_dict(orient="records"):
        def _opt_float(key: str) -> float | None:
            v = row.get(key)
            if v is None or (isinstance(v, float) and math.isnan(v)) or str(v).strip() == "":
                return None
            return float(v)

        def _text(key: str, default: str = "") -> str:
            v = row.get(key)
            if v is None or (isinstance(v, float) and math.isnan(v)):
                return default
            return str(v).strip()

        contract = AiReplayContract(
            sample_id=_text("sample_id"),
            symbol=_text("symbol").upper(),
            decision_date=_norm_date(_text("decision_date")).strftime("%Y-%m-%d"),
            direction=_text("direction").lower(),
            primary_pattern=_text("primary_pattern").upper(),
            internal_label=_text("internal_label", "none"),
            market_cycle=_text("market_cycle", "unknown"),
            order_branch=_text("order_branch").lower(),
            entry_trigger=_opt_float("entry_trigger"),
            structural_stop=float(row["structural_stop"]),
            first_obstacle=float(row["first_obstacle"]),
            target_price=float(row["target_price"]),
            max_hold_bars=int(float(row["max_hold_bars"])),
            gap_policy=_text("gap_policy", "skip").lower(),
            label_source=_text("label_source"),
            reviewer_id=_text("reviewer_id"),
            daily_context_window=_text("daily_context_window", "<2y"),
            event_context=_text("event_context", "event_context_pending"),
            lineage_id=_text("lineage_id"),
            daily_ema20_slope=_text("daily_ema20_slope", "unknown"),
            daily_ema50_slope=_text("daily_ema50_slope", "unknown"),
            h_l_ema_slope_gate=_text("h_l_ema_slope_gate", "not_applicable"),
            meta_confluence=_text("meta_confluence", "absent"),
            meta_zone=_text("meta_zone", ""),
            meta_components=_text("meta_components", ""),
            pre_entry_space_R=_opt_float("pre_entry_space_R"),
            space_status=_text("space_status", "unknown"),
            chart_sha256=_text("chart_sha256", ""),
            confidence=float(row["confidence"]) if _opt_float("confidence") is not None else 0.5,
        )
        validate_ai_contract(contract)
        contracts.append(contract)
    return contracts


class _AiContractReplayStrategy(Strategy):
    contract: AiReplayContract | None = None
    decision_ts: pd.Timestamp | None = None

    def init(self) -> None:
        self._order_submitted = False
        self._entry_bar: int | None = None
        self._time_exit_submitted = False
        self._time_exit_request_bar: int | None = None

    def next(self) -> None:
        contract = self.contract
        assert contract is not None and self.decision_ts is not None
        current_date = _norm_date(self.data.index[-1])
        current_bar = len(self.data) - 1
        if not self._order_submitted and current_date == self.decision_ts:
            order_fn = self.buy if contract.direction == "long" else self.sell
            kwargs: dict[str, Any] = {
                "size": 1,
                "tag": contract.sample_id,
                "sl": contract.structural_stop,
                "tp": contract.target_price,
            }
            if contract.order_branch == "stop_confirmation":
                kwargs["stop"] = contract.entry_trigger
            elif contract.order_branch == "limit_retest":
                kwargs["limit"] = contract.entry_trigger
            order_fn(**kwargs)
            self._order_submitted = True
            return

        if self.position:
            if self._entry_bar is None:
                active = list(self.trades)
                if not active:
                    return
                self._entry_bar = min(int(t.entry_bar) for t in active)
            if (
                not self._time_exit_submitted
                and current_bar - self._entry_bar >= contract.max_hold_bars
            ):
                self.position.close()
                self._time_exit_submitted = True
                self._time_exit_request_bar = current_bar


def _first_opportunity(
    bars: pd.DataFrame, contract: AiReplayContract, decision_ts: pd.Timestamp
) -> dict[str, Any] | None:
    if contract.order_branch == "market_close":
        return {"date": decision_ts, "gap_through": False}
    assert contract.entry_trigger is not None
    future = bars.loc[bars.index > decision_ts]
    if future.empty:
        return None
    trig = contract.entry_trigger
    highs = future["High"].to_numpy(dtype=float)
    lows = future["Low"].to_numpy(dtype=float)
    opens = future["Open"].to_numpy(dtype=float)
    is_long = contract.direction == "long"
    if contract.order_branch == "stop_confirmation":
        touched = highs >= trig if is_long else lows <= trig
        gap_through = opens > trig if is_long else opens < trig
    else:
        touched = lows <= trig if is_long else highs >= trig
        gap_through = opens < trig if is_long else opens > trig
    hits = np.flatnonzero(touched)
    if hits.size == 0:
        return None
    idx = int(hits[0])
    return {"date": _norm_date(future.index[idx]), "gap_through": bool(gap_through[idx])}


def _entry_bar_protective(contract: AiReplayContract, row: pd.Series) -> str | None:
    if contract.order_branch == "market_close":
        return None
    is_long = contract.direction == "long"
    stop_hit = row["Low"] <= contract.structural_stop if is_long else row["High"] >= contract.structural_stop
    target_hit = row["High"] >= contract.target_price if is_long else row["Low"] <= contract.target_price
    if bool(stop_hit) == bool(target_hit):
        return None
    assert contract.entry_trigger is not None
    is_limit = contract.order_branch == "limit_retest"
    at_open = (
        (row["Open"] <= contract.entry_trigger if is_long else row["Open"] >= contract.entry_trigger)
        if is_limit
        else (row["Open"] >= contract.entry_trigger if is_long else row["Open"] <= contract.entry_trigger)
    )
    if stop_hit:
        close_proves = (
            row["Close"] <= contract.structural_stop
            if is_long
            else row["Close"] >= contract.structural_stop
        )
        return "stop" if (at_open or close_proves or is_limit) else None
    close_proves = (
        row["Close"] >= contract.target_price
        if is_long
        else row["Close"] <= contract.target_price
    )
    return "target" if (at_open or close_proves or not is_limit) else None


def _classify_exit(contract: AiReplayContract, exit_price: float) -> str:
    if contract.direction == "long":
        if exit_price >= contract.target_price - _PRICE_TOLERANCE:
            return "target"
        if exit_price <= contract.structural_stop + _PRICE_TOLERANCE:
            return "stop"
    else:
        if exit_price <= contract.target_price + _PRICE_TOLERANCE:
            return "target"
        if exit_price >= contract.structural_stop - _PRICE_TOLERANCE:
            return "stop"
    return "data_end"


def _base_row(contract: AiReplayContract, *, fill_status: str, reason: str) -> dict[str, Any]:
    return {
        "screener_version": SCREENER_VERSION,
        "backtesting_version": getattr(backtesting, "__version__", "unknown"),
        "sample_id": contract.sample_id,
        "symbol": contract.symbol,
        "decision_date": contract.decision_date,
        "direction": contract.direction,
        "primary_pattern": contract.primary_pattern,
        "internal_label": contract.internal_label,
        "market_cycle": contract.market_cycle,
        "order_branch": contract.order_branch,
        "label_source": contract.label_source,
        "reviewer_id": contract.reviewer_id,
        "lineage_id": contract.lineage_id,
        "daily_context_window": contract.daily_context_window,
        "space_status": contract.space_status,
        "pre_entry_space_R": contract.pre_entry_space_R,
        "planned_entry_trigger": contract.entry_trigger,
        "structural_stop": contract.structural_stop,
        "first_obstacle": contract.first_obstacle,
        "target_price": contract.target_price,
        "max_hold_bars": contract.max_hold_bars,
        "gap_policy": contract.gap_policy,
        "confidence": contract.confidence,
        "fill_status": fill_status,
        "gap_through": None,
        "entry_date": None,
        "entry_price": None,
        "exit_date": None,
        "exit_price": None,
        "exit_reason": reason,
        "trade_result": "not-applicable",
        "evidence_status": "not-a-trade" if fill_status != "unproven" else "excluded",
        "ambiguous_intrabar": "no",
        "first_obstacle_hit": "unknown",
        "space_to_first_obstacle_R": None,
        "space_gate": "unknown",
        "risk_per_unit": None,
        "net_pnl": None,
        "commission_paid": None,
        "realized_R": None,
        "bars_held": None,
        "engine_warnings": "",
    }


def replay_ai_contract(
    contract: AiReplayContract,
    symbol_bars: pd.DataFrame,
    *,
    commission: float = 0.0,
    spread: float = 0.0,
    cash: float = 1_000_000.0,
) -> dict[str, Any]:
    """Replay one pre-entry frozen AiReplayContract on local OHLCV bars."""
    validate_ai_contract(contract)
    decision_ts = _norm_date(contract.decision_date)
    if symbol_bars.empty:
        return _base_row(contract, fill_status="unproven", reason="symbol-data-missing")
    if decision_ts not in symbol_bars.index:
        return _base_row(contract, fill_status="unproven", reason="decision-date-missing")

    entry_ref = (
        float(symbol_bars.loc[decision_ts, "Close"])
        if contract.order_branch == "market_close"
        else contract.entry_trigger
    )
    validate_ai_contract(contract, entry_reference=entry_ref)

    opp = _first_opportunity(symbol_bars, contract, decision_ts)
    if opp is None:
        return _base_row(contract, fill_status="no-fill", reason="no-entry-trigger")
    if opp["gap_through"] and contract.gap_policy == "skip":
        row = _base_row(contract, fill_status="opening-skip", reason="opening-gap-skipped")
        row["gap_through"] = True
        return row
    if opp["gap_through"]:
        gap_open = float(symbol_bars.loc[opp["date"], "Open"])
        try:
            validate_ai_contract(contract, entry_reference=gap_open)
        except AiReplayValidationError as exc:
            row = _base_row(contract, fill_status="unproven", reason="gap-reprice-required")
            row["gap_through"] = True
            row["engine_warnings"] = str(exc)
            return row

    # Slice strictly around [decision_ts .. opp_date + max_hold_bars + buffer] for 50x faster
    # backtesting.py replay without altering any entry/fill/exit/ambiguous-bar semantics.
    dec_loc = symbol_bars.index.get_loc(decision_ts)
    opp_loc = symbol_bars.index.get_loc(opp["date"])
    dec_pos = int(dec_loc) if isinstance(dec_loc, (int, np.integer)) else int(np.flatnonzero(dec_loc)[0])
    opp_pos = int(opp_loc) if isinstance(opp_loc, (int, np.integer)) else int(np.flatnonzero(opp_loc)[0])
    s_start = max(0, dec_pos - 1)
    s_end = min(len(symbol_bars), opp_pos + contract.max_hold_bars + 6)
    replay_bars = symbol_bars.iloc[s_start:s_end] if (s_end - s_start) >= 2 else symbol_bars

    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        stats = Backtest(
            replay_bars,
            _AiContractReplayStrategy,
            cash=cash,
            commission=commission,
            spread=spread,
            exclusive_orders=True,
            finalize_trades=True,
            trade_on_close=(contract.order_branch == "market_close"),
        ).run(contract=contract, decision_ts=decision_ts)

    trades = stats["_trades"]
    if trades.empty:
        cash_rejected = any(_INSUFFICIENT_MARGIN_WARNING in str(w.message) for w in captured)
        row = _base_row(
            contract,
            fill_status="unproven" if cash_rejected else "no-fill",
            reason="insufficient-cash" if cash_rejected else "no-entry-fill",
        )
        row["gap_through"] = bool(opp["gap_through"])
        row["engine_warnings"] = " | ".join(str(w.message) for w in captured)
        return row

    trade = trades.iloc[0].copy()
    entry_bar = int(trade["EntryBar"])
    entry_row = replay_bars.iloc[entry_bar]
    resolved_entry_exit = _entry_bar_protective(contract, entry_row)
    if resolved_entry_exit is not None:
        resolved_price = (
            contract.structural_stop if resolved_entry_exit == "stop" else contract.target_price
        )
        trade["ExitBar"] = entry_bar
        trade["ExitTime"] = replay_bars.index[entry_bar]
        trade["ExitPrice"] = resolved_price
        trade["Commission"] = commission * (abs(float(trade["EntryPrice"])) + abs(resolved_price))
        sign = 1 if contract.direction == "long" else -1
        trade["PnL"] = (resolved_price - float(trade["EntryPrice"])) * sign - trade["Commission"]

    exit_bar = int(trade["ExitBar"])
    entry_price = float(trade["EntryPrice"])
    exit_price = float(trade["ExitPrice"])
    risk = abs(entry_price - contract.structural_stop)
    if risk <= 0:
        return _base_row(contract, fill_status="unproven", reason="zero-realized-risk")

    strat = stats["_strategy"]
    time_exit_sub = resolved_entry_exit is None and bool(getattr(strat, "_time_exit_submitted", False))
    req_bar = getattr(strat, "_time_exit_request_bar", None)
    expected_te_bar = (
        (req_bar if contract.order_branch == "market_close" else req_bar + 1)
        if (time_exit_sub and req_bar is not None)
        else None
    )
    time_exit_exec = time_exit_sub and expected_te_bar is not None and exit_bar == expected_te_bar
    protective_reason = _classify_exit(contract, exit_price)
    path_end_bar = (
        (exit_bar if contract.order_branch == "market_close" else max(entry_bar, exit_bar - 1))
        if time_exit_exec
        else (max(entry_bar, exit_bar - 1) if protective_reason == "data_end" else exit_bar)
    )

    ambig = _find_ambiguous_bar(
        replay_bars,
        contract.direction,
        contract.structural_stop,
        contract.target_price,
        entry_bar,
        path_end_bar,
        include_entry=(contract.order_branch != "market_close"),
    )
    obstacle_hit = _first_obstacle_hit(
        replay_bars,
        contract.direction,
        contract.first_obstacle,
        entry_bar,
        path_end_bar,
    )

    net_pnl = float(trade["PnL"])
    comm_paid = float(trade["Commission"])
    if ambig is not None:
        exit_reason = "ambiguous_intrabar_stop_target"
        trade_result = "pending"
        realized_r: float | None = None
        evidence_status = "excluded_ambiguous"
    elif time_exit_exec:
        exit_reason = "time_exit"
        realized_r = round(net_pnl / risk, 4)
        trade_result = _label_realized_r(realized_r)
        evidence_status = "comparable"
    elif time_exit_sub or protective_reason == "data_end":
        exit_reason = "data_end"
        trade_result = "pending"
        realized_r = None
        evidence_status = "excluded_incomplete_horizon"
    else:
        exit_reason = protective_reason
        realized_r = round(net_pnl / risk, 4)
        trade_result = _label_realized_r(realized_r)
        evidence_status = "comparable"

    is_long = contract.direction == "long"
    actual_space_r = (
        (contract.first_obstacle - entry_price) / risk
        if is_long
        else (entry_price - contract.first_obstacle) / risk
    )
    row = _base_row(contract, fill_status="filled", reason=exit_reason)
    row.update(
        {
            "gap_through": bool(opp["gap_through"]),
            "entry_date": _norm_date(trade["EntryTime"]).strftime("%Y-%m-%d"),
            "entry_price": round(entry_price, 4),
            "exit_date": _norm_date(trade["ExitTime"]).strftime("%Y-%m-%d"),
            "exit_price": round(exit_price, 4),
            "exit_reason": exit_reason,
            "trade_result": trade_result,
            "evidence_status": evidence_status,
            "ambiguous_intrabar": "yes" if ambig is not None else "no",
            "first_obstacle_hit": "unknown" if ambig is not None else ("yes" if obstacle_hit else "no"),
            "space_to_first_obstacle_R": round(actual_space_r, 3),
            "space_gate": _space_gate(actual_space_r),
            "risk_per_unit": round(risk, 4),
            "net_pnl": round(net_pnl, 4),
            "commission_paid": round(comm_paid, 4),
            "realized_R": realized_r,
            "bars_held": exit_bar - entry_bar,
            "engine_warnings": " | ".join(str(w.message) for w in captured),
        }
    )
    return row


def replay_ai_contracts(
    contracts: Iterable[AiReplayContract],
    universe: Mapping[str, pd.DataFrame],
    *,
    commission: float = 0.0,
    spread: float = 0.0,
    cash: float = 1_000_000.0,
) -> list[dict[str, Any]]:
    return [
        replay_ai_contract(
            contract,
            universe.get(contract.symbol, pd.DataFrame()),
            commission=commission,
            spread=spread,
            cash=cash,
        )
        for contract in contracts
    ]


def _max_drawdown_r(r_series: Sequence[float]) -> float:
    if not r_series:
        return 0.0
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in r_series:
        equity += r
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 4)


def _summarize_slice(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    filled = [r for r in rows if r["fill_status"] == "filled"]
    comparable = [
        r
        for r in filled
        if r["evidence_status"] == "comparable"
        and r["trade_result"] in {"win", "loss", "scratch"}
        and r["realized_R"] is not None
    ]
    comparable_sorted = sorted(
        comparable, key=lambda r: (str(r.get("entry_date") or r["decision_date"]), r["sample_id"])
    )
    r_vals = [float(r["realized_R"]) for r in comparable_sorted]
    wins = sum(1 for r in comparable_sorted if r["trade_result"] == "win")
    losses = sum(1 for r in comparable_sorted if r["trade_result"] == "loss")
    scratches = sum(1 for r in comparable_sorted if r["trade_result"] == "scratch")
    gross_w = sum(x for x in r_vals if x > 0)
    gross_l = sum(x for x in r_vals if x < 0)
    pf = round(gross_w / abs(gross_l), 3) if gross_l < 0 else None
    obs_hits = sum(1 for r in comparable_sorted if r.get("first_obstacle_hit") == "yes")

    return {
        "contract_count": total,
        "filled_count": len(filled),
        "no_fill_count": sum(1 for r in rows if r["fill_status"] == "no-fill"),
        "opening_skip_count": sum(1 for r in rows if r["fill_status"] == "opening-skip"),
        "ambiguous_excluded_count": sum(1 for r in rows if r["ambiguous_intrabar"] == "yes"),
        "completed_comparable_count": len(comparable_sorted),
        "wins": wins,
        "losses": losses,
        "scratches": scratches,
        "win_rate_pct": round(wins / len(comparable_sorted) * 100.0, 2) if comparable_sorted else None,
        "avg_realized_R": round(float(np.mean(r_vals)), 4) if r_vals else None,
        "median_realized_R": round(float(np.median(r_vals)), 4) if r_vals else None,
        "total_realized_R": round(float(np.sum(r_vals)), 4) if r_vals else None,
        "profit_factor": pf,
        "max_drawdown_R": _max_drawdown_r(r_vals),
        "first_obstacle_hit_rate_pct": (
            round(obs_hits / len(comparable_sorted) * 100.0, 2) if comparable_sorted else None
        ),
    }


def build_ai_replay_summary(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Build stratified evaluation metrics with explicit AI/automated provenance."""
    overall = _summarize_slice(results)

    def _stratify(key: str) -> dict[str, Any]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for row in results:
            label = str(row.get(key) or "unknown")
            buckets.setdefault(label, []).append(row)
        return {k: _summarize_slice(v) for k, v in sorted(buckets.items())}

    return {
        "screener_version": SCREENER_VERSION,
        "provenance_scope": "research_only / ai_automated_replay / not_human_chart_review",
        "overall": overall,
        "by_primary_pattern": _stratify("primary_pattern"),
        "by_market_cycle": _stratify("market_cycle"),
        "by_label_source": _stratify("label_source"),
        "by_direction": _stratify("direction"),
        "by_space_status": _stratify("space_status"),
        "limitations": [
            "AI/automated replay provenance is strictly isolated from human_chart_review contracts.",
            "Descriptive research evaluation only; does not authorize production trading.",
            "Same-bar stop/target conflicts and incomplete horizons are excluded from completed stats.",
        ],
    }


def export_ai_replay_artifacts(
    results: Sequence[dict[str, Any]],
    summary: Mapping[str, Any],
    output_dir: str | Path,
) -> dict[str, str]:
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    results_path = out_root / "ai_replay_results.csv"
    summary_path = out_root / "ai_replay_summary.json"

    df = pd.DataFrame(list(results))
    csv_bytes = df.to_csv(index=False).encode("utf-8")
    results_path.write_bytes(csv_bytes)

    enriched = dict(summary)
    enriched["results_file_sha256"] = sha256_bytes(csv_bytes)
    summary_path.write_text(
        json.dumps(enriched, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "results_csv": str(results_path),
        "summary_json": str(summary_path),
    }
