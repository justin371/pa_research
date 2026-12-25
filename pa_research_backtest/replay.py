"""Auditable single-contract and batch replay execution over backtesting.py."""

from __future__ import annotations

import math
from typing import Any, Iterable
import warnings

import backtesting
from backtesting import Backtest, Strategy
import numpy as np
import pandas as pd

from .contracts import (
    BacktestContract,
    ContractValidationError,
    ENGINE_VERSION,
    TRADE_RESULTS,
    _STRICT_SPACE_STATUSES,
    _contract_eligibility,
    _contract_space_bucket,
    _event_bucket,
    _is_finite_numeric,
    _normalise_date_index,
    _normalise_space_status,
    validate_contract,
)

_R_TOLERANCE = 1e-12
_PRICE_TOLERANCE = 1e-9
_INSUFFICIENT_MARGIN_WARNING = "Broker canceled the order due to insufficient margin"


def _first_entry_opportunity(
    prices: pd.DataFrame, contract: BacktestContract
) -> dict[str, Any] | None:
    if contract.order_branch == "market_close":
        return {"date": contract.decision_date, "gap_through": False}
    assert contract.entry_trigger is not None
    future = prices.loc[prices.index > contract.decision_date]
    if future.empty:
        return None

    trigger = contract.entry_trigger
    highs = future["High"].to_numpy(dtype=float, copy=False)
    lows = future["Low"].to_numpy(dtype=float, copy=False)
    opens = future["Open"].to_numpy(dtype=float, copy=False)
    is_long = contract.direction == "long"

    if contract.order_branch == "stop_confirmation":
        touched = highs >= trigger if is_long else lows <= trigger
        gap_through = opens > trigger if is_long else opens < trigger
    else:
        touched = lows <= trigger if is_long else highs >= trigger
        gap_through = opens < trigger if is_long else opens > trigger

    hits = np.flatnonzero(touched)
    if hits.size == 0:
        return None
    first = int(hits[0])
    return {
        "date": _normalise_date_index(future.index[first]),
        "gap_through": bool(gap_through[first]),
    }


def _base_result(contract: BacktestContract, *, fill_status: str, reason: str) -> dict[str, Any]:
    eligibility = _contract_eligibility(contract)
    if eligibility == "observation_only":
        evidence_status = "observation_only"
    elif fill_status == "unproven":
        evidence_status = "excluded"
    else:
        evidence_status = "not-a-trade"
    return {
        "engine_version": ENGINE_VERSION,
        "backtesting_version": getattr(backtesting, "__version__", "unknown"),
        "sample_id": contract.sample_id,
        "symbol": contract.symbol,
        "decision_date": contract.decision_date.strftime("%Y-%m-%d"),
        "direction": contract.direction,
        "primary_pattern": contract.primary_pattern,
        "internal_label": contract.internal_label,
        "lineage_id": contract.lineage_id,
        "daily_ema20_slope": contract.daily_ema20_slope,
        "daily_ema50_slope": contract.daily_ema50_slope,
        "h_l_ema_slope_gate": contract.h_l_ema_slope_gate,
        "h_l_pullback_location": contract.h_l_pullback_location,
        "meta_confluence": contract.meta_confluence,
        "meta_zone": contract.meta_zone,
        "meta_components": contract.meta_components,
        "pre_entry_space_R": contract.pre_entry_space_R,
        "space_status": contract.space_status,
        "contract_space_bucket": _contract_space_bucket(
            contract.space_status, contract.pre_entry_space_R
        ),
        "event_bucket": _event_bucket(contract.event_context),
        "contract_eligibility": eligibility,
        "pre_entry_provenance_status": "complete",
        "pre_entry_provenance_missing_fields": "",
        "order_branch": contract.order_branch,
        "event_context": contract.event_context,
        "label_source": contract.label_source,
        "daily_context_window": contract.daily_context_window,
        "major_high_low_review": contract.major_high_low_review,
        "ema20_50_200_review": contract.ema20_50_200_review,
        "contract_frozen": contract.contract_frozen,
        "market_context_id": contract.market_context_id,
        "planned_entry_trigger": contract.entry_trigger,
        "structural_stop": contract.structural_stop,
        "first_obstacle": contract.first_obstacle,
        "target_price": contract.target_price,
        "max_hold_bars": contract.max_hold_bars,
        "gap_policy": contract.gap_policy,
        "fill_status": fill_status,
        "gap_through": None,
        "gap_adjustment": "not_applicable",
        "entry_date": None,
        "entry_price": None,
        "exit_date": None,
        "exit_price": None,
        "exit_reason": reason,
        "path_result": reason,
        "trade_result": "not-applicable",
        "evidence_status": evidence_status,
        "win_rate_eligible": "no",
        "ambiguous_intrabar": "no",
        "ambiguous_bar": None,
        "first_obstacle_hit": "unknown",
        "space_to_first_obstacle_R": None,
        "space_gate": "unknown",
        "risk_per_unit": None,
        "gross_pnl": None,
        "net_pnl": None,
        "commission_paid": None,
        "realized_R": None,
        "bars_held": None,
        "engine_warnings": "",
    }


def _find_ambiguous_bar(
    prices: pd.DataFrame,
    direction: str,
    structural_stop: float,
    target_price: float,
    entry_bar: int,
    exit_bar: int,
    *,
    include_entry: bool = False,
) -> pd.Timestamp | None:
    # A close entry has no exposure to the preceding intraday range; a
    # stop/limit entry does. Never silently discard its SL/TP conflict.
    start_bar = entry_bar if include_entry else entry_bar + 1
    end_bar = min(exit_bar, len(prices) - 1) + 1
    if start_bar >= end_bar:
        return None
    lows = prices["Low"].to_numpy(dtype=float, copy=False)[start_bar:end_bar]
    highs = prices["High"].to_numpy(dtype=float, copy=False)[start_bar:end_bar]
    if direction == "long":
        conflicts = (lows <= structural_stop) & (highs >= target_price)
    else:
        conflicts = (highs >= structural_stop) & (lows <= target_price)
    hits = np.flatnonzero(conflicts)
    if hits.size == 0:
        return None
    return _normalise_date_index(prices.index[start_bar + int(hits[0])])


def _first_obstacle_hit(
    prices: pd.DataFrame,
    direction: str,
    first_obstacle: float,
    entry_bar: int,
    exit_bar: int,
) -> bool:
    start_bar = entry_bar + 1
    end_bar = min(exit_bar, len(prices) - 1) + 1
    if start_bar >= end_bar:
        return False
    if direction == "long":
        highs = prices["High"].to_numpy(dtype=float, copy=False)[start_bar:end_bar]
        return bool(np.any(highs >= first_obstacle))
    lows = prices["Low"].to_numpy(dtype=float, copy=False)[start_bar:end_bar]
    return bool(np.any(lows <= first_obstacle))


def _space_gate(space_r: float | None) -> str:
    if space_r is None or not math.isfinite(space_r):
        return "unknown"
    if space_r <= 0:
        return "blocked"
    if space_r < 1:
        return "borderline"
    return "positive"


def _classify_protective_exit(contract: BacktestContract, exit_price: float) -> str:
    """Classify a non-time exit even when the exit bar gaps through a level."""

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


def _entry_bar_protective_exit(contract: BacktestContract, row: pd.Series) -> str | None:
    """Prove a single protective hit after entry under continuous OHLC paths."""

    if contract.order_branch == "market_close":
        return None
    is_long = contract.direction == "long"
    stop_hit = (
        row["Low"] <= contract.structural_stop
        if is_long
        else row["High"] >= contract.structural_stop
    )
    target_hit = (
        row["High"] >= contract.target_price
        if is_long
        else row["Low"] <= contract.target_price
    )
    if bool(stop_hit) == bool(target_hit):
        return None
    is_limit = contract.order_branch == "limit_retest"
    assert contract.entry_trigger is not None
    if is_limit:
        at_open = (
            row["Open"] <= contract.entry_trigger
            if is_long
            else row["Open"] >= contract.entry_trigger
        )
    else:
        at_open = (
            row["Open"] >= contract.entry_trigger
            if is_long
            else row["Open"] <= contract.entry_trigger
        )
    reason = "stop" if stop_hit else "target"
    if stop_hit:
        close_proves_hit = (
            row["Close"] <= contract.structural_stop
            if is_long
            else row["Close"] >= contract.structural_stop
        )
    else:
        close_proves_hit = (
            row["Close"] >= contract.target_price
            if is_long
            else row["Close"] <= contract.target_price
        )
    if at_open or close_proves_hit or (is_limit and stop_hit) or (not is_limit and target_hit):
        return reason
    return None


def _label_realized_r(realized_r: float) -> str:
    if realized_r > _R_TOLERANCE:
        return "win"
    if realized_r < -_R_TOLERANCE:
        return "loss"
    return "scratch"


class _ContractReplayStrategy(Strategy):
    """Single-contract execution strategy parameterized via Backtest.run kwargs."""

    contract: BacktestContract | None = None

    def init(self) -> None:
        self._order_submitted = False
        self._entry_bar: int | None = None
        self._time_exit_submitted = False
        self._time_exit_request_bar: int | None = None

    def next(self) -> None:
        contract = self.contract
        assert contract is not None
        current_date = _normalise_date_index(self.data.index[-1])
        current_bar = len(self.data) - 1
        if not self._order_submitted and current_date == contract.decision_date:
            order_fn = self.buy if contract.direction == "long" else self.sell
            order_kwargs: dict[str, Any] = {
                "size": 1,
                "tag": contract.sample_id,
                "sl": contract.structural_stop,
                "tp": contract.target_price,
            }
            if contract.order_branch == "stop_confirmation":
                order_kwargs["stop"] = contract.entry_trigger
            elif contract.order_branch == "limit_retest":
                order_kwargs["limit"] = contract.entry_trigger
            order_fn(**order_kwargs)
            self._order_submitted = True
            return

        if self.position:
            if self._entry_bar is None:
                active_trades = list(self.trades)
                if not active_trades:
                    return
                # Use backtesting.py's actual entry bar. With trade_on_close=True,
                # a market-close order becomes visible one iteration later.
                self._entry_bar = min(int(trade.entry_bar) for trade in active_trades)
            if (
                not self._time_exit_submitted
                and current_bar - self._entry_bar >= contract.max_hold_bars
            ):
                self.position.close()
                self._time_exit_submitted = True
                self._time_exit_request_bar = current_bar


def _check_gap_entry(
    contract: BacktestContract,
    symbol_prices: pd.DataFrame,
    opportunity: dict[str, Any],
) -> dict[str, Any] | None:
    if not opportunity["gap_through"]:
        return None
    if contract.gap_policy == "skip":
        result = _base_result(contract, fill_status="opening-skip", reason="opening-gap-skipped")
        result["gap_through"] = True
        result["gap_adjustment"] = "skipped"
        return result

    gap_open = float(symbol_prices.loc[opportunity["date"], "Open"])
    try:
        validate_contract(contract, entry_reference=gap_open)
        gap_risk = abs(gap_open - contract.structural_stop)
        gap_space = abs(contract.first_obstacle - gap_open) / gap_risk
        if (
            _normalise_space_status(contract.space_status) in _STRICT_SPACE_STATUSES
            and gap_space < 1.0 - _R_TOLERANCE
        ):
            raise ContractValidationError(
                "actual gap-open space is below the frozen >=1R requirement"
            )
    except ContractValidationError as exc:
        result = _base_result(contract, fill_status="unproven", reason="gap-reprice-required")
        result["gap_through"] = True
        result["gap_adjustment"] = "reprice_required"
        result["engine_warnings"] = str(exc)
        return result
    return None


def _slice_symbol_prices(
    prices: pd.DataFrame,
    symbol: str,
    symbol_prices_by_symbol: dict[str, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    if symbol_prices_by_symbol is not None:
        return symbol_prices_by_symbol.get(symbol, pd.DataFrame())
    symbol_prices = prices.loc[prices["Symbol"] == symbol]
    if symbol_prices.empty:
        return symbol_prices
    sliced = symbol_prices.drop(columns=["Symbol"])
    return sliced if sliced.index.is_monotonic_increasing else sliced.sort_index()


def _validate_run_params(*, commission: float, spread: float, cash: float) -> None:
    if (
        not _is_finite_numeric(commission)
        or not _is_finite_numeric(spread)
        or not _is_finite_numeric(cash)
        or float(commission) < 0
        or float(spread) < 0
        or float(cash) <= 0
    ):
        raise ValueError(
            "commission and spread must be finite and non-negative; "
            "cash must be finite and positive"
        )


def _run_contract_with_symbol_prices(
    contract: BacktestContract,
    symbol_prices: pd.DataFrame,
    *,
    commission: float,
    spread: float,
    cash: float,
) -> dict[str, Any]:
    _validate_run_params(commission=commission, spread=spread, cash=cash)
    validate_contract(contract)
    eligibility = _contract_eligibility(contract)
    if eligibility == "observation_only":
        return _base_result(
            contract, fill_status="not-traded", reason="h-l-ema-slope-gate-failed"
        )
    if eligibility == "pending":
        return _base_result(
            contract, fill_status="unproven", reason="h-l-ema-slope-gate-pending"
        )
    if symbol_prices.empty:
        return _base_result(contract, fill_status="unproven", reason="symbol-data-missing")
    if contract.decision_date not in symbol_prices.index:
        return _base_result(contract, fill_status="unproven", reason="decision-date-missing")
    decision_position = symbol_prices.index.get_indexer([contract.decision_date])[0]
    if decision_position <= 0:
        return _base_result(
            contract, fill_status="unproven", reason="decision-date-needs-prior-bar"
        )

    entry_reference = (
        float(symbol_prices.loc[contract.decision_date, "Close"])
        if contract.order_branch == "market_close"
        else contract.entry_trigger
    )
    validate_contract(contract, entry_reference=entry_reference)
    opportunity = _first_entry_opportunity(symbol_prices, contract)
    if opportunity is None:
        return _base_result(contract, fill_status="no-fill", reason="no-entry-trigger")
    gap_short_circuit = _check_gap_entry(contract, symbol_prices, opportunity)
    if gap_short_circuit is not None:
        return gap_short_circuit

    trade_on_close = contract.order_branch == "market_close"
    with warnings.catch_warnings(record=True) as captured_warnings:
        warnings.simplefilter("always")
        stats = Backtest(
            symbol_prices,
            _ContractReplayStrategy,
            cash=cash,
            commission=commission,
            spread=spread,
            exclusive_orders=True,
            finalize_trades=True,
            trade_on_close=trade_on_close,
        ).run(contract=contract)

    trades = stats["_trades"]
    if trades.empty:
        cash_rejected = any(
            _INSUFFICIENT_MARGIN_WARNING in str(item.message) for item in captured_warnings
        )
        result = _base_result(
            contract,
            fill_status="unproven" if cash_rejected else "no-fill",
            reason=(
                "configuration-error-insufficient-cash"
                if cash_rejected
                else "no-entry-fill"
            ),
        )
        result["gap_through"] = bool(opportunity["gap_through"])
        if opportunity["gap_through"]:
            result["gap_adjustment"] = (
                "accepted_open" if contract.gap_policy == "accept_open" else "flag_only"
            )
        result["engine_warnings"] = " | ".join(str(item.message) for item in captured_warnings)
        return result
    if len(trades) != 1:
        raise RuntimeError(f"{contract.sample_id}: expected one trade, got {len(trades)}")

    return _build_filled_result(
        contract=contract,
        symbol_prices=symbol_prices,
        trade=trades.iloc[0].copy(),
        strategy_state=stats["_strategy"],
        opportunity=opportunity,
        commission=commission,
        captured_warnings=captured_warnings,
    )


def _build_filled_result(
    *,
    contract: BacktestContract,
    symbol_prices: pd.DataFrame,
    trade: pd.Series,
    strategy_state: Any,
    opportunity: dict[str, Any],
    commission: float,
    captured_warnings: list[warnings.WarningMessage],
) -> dict[str, Any]:
    entry_bar = int(trade["EntryBar"])
    entry_row = symbol_prices.iloc[entry_bar]
    resolved_entry_exit = _entry_bar_protective_exit(contract, entry_row)
    if resolved_entry_exit is not None:
        resolved_price = (
            contract.structural_stop
            if resolved_entry_exit == "stop"
            else contract.target_price
        )
        trade["ExitBar"] = entry_bar
        trade["ExitTime"] = symbol_prices.index[entry_bar]
        trade["ExitPrice"] = resolved_price
        trade["Commission"] = commission * (
            abs(float(trade["EntryPrice"])) + abs(resolved_price)
        )
        direction_sign = 1 if contract.direction == "long" else -1
        trade["PnL"] = (
            (resolved_price - float(trade["EntryPrice"])) * direction_sign
            - trade["Commission"]
        )

    exit_bar = int(trade["ExitBar"])
    entry_price = float(trade["EntryPrice"])
    exit_price = float(trade["ExitPrice"])
    risk_per_unit = abs(entry_price - contract.structural_stop)
    if risk_per_unit <= 0:
        raise ContractValidationError(f"{contract.sample_id}: realized risk is zero")

    time_exit_submitted = resolved_entry_exit is None and bool(
        getattr(strategy_state, "_time_exit_submitted", False)
    )
    time_exit_request_bar = getattr(strategy_state, "_time_exit_request_bar", None)
    expected_time_exit_bar = None
    if time_exit_submitted and time_exit_request_bar is not None:
        expected_time_exit_bar = (
            time_exit_request_bar
            if contract.order_branch == "market_close"
            else time_exit_request_bar + 1
        )
    time_exit_executed = (
        time_exit_submitted
        and expected_time_exit_bar is not None
        and exit_bar == expected_time_exit_bar
    )
    protective_exit_reason = _classify_protective_exit(contract, exit_price)

    time_exit_path_end_bar = (
        exit_bar
        if contract.order_branch == "market_close" and time_exit_executed
        else max(entry_bar, exit_bar - 1)
    )
    path_end_bar = (
        time_exit_path_end_bar
        if time_exit_executed
        else max(entry_bar, exit_bar - 1)
        if protective_exit_reason == "data_end"
        else exit_bar
    )

    is_long = contract.direction == "long"
    exit_open = float(symbol_prices.iloc[exit_bar]["Open"])
    stop_gap_at_exit_open = (
        exit_bar > entry_bar
        and protective_exit_reason == "stop"
        and math.isclose(exit_price, exit_open, rel_tol=1e-12, abs_tol=1e-12)
        and (
            exit_open <= contract.structural_stop
            if is_long
            else exit_open >= contract.structural_stop
        )
    )
    if stop_gap_at_exit_open:
        path_end_bar = exit_bar - 1

    ambiguous_date = _find_ambiguous_bar(
        symbol_prices,
        contract.direction,
        contract.structural_stop,
        contract.target_price,
        entry_bar,
        path_end_bar,
        include_entry=contract.order_branch != "market_close",
    )
    entry_stop_hit = (
        entry_row["Low"] <= contract.structural_stop
        if is_long
        else entry_row["High"] >= contract.structural_stop
    )
    entry_target_hit = (
        entry_row["High"] >= contract.target_price
        if is_long
        else entry_row["Low"] <= contract.target_price
    )
    entry_fill_unresolved = (
        contract.order_branch != "market_close"
        and (entry_stop_hit or entry_target_hit)
        and exit_bar != entry_bar
    )

    obstacle_hit = _first_obstacle_hit(
        symbol_prices,
        contract.direction,
        contract.first_obstacle,
        entry_bar,
        path_end_bar,
    )
    entry_obstacle_unknown = False
    if contract.order_branch != "market_close":
        touched = (
            entry_row["High"] >= contract.first_obstacle
            if is_long
            else entry_row["Low"] <= contract.first_obstacle
        )
        if touched:
            assert contract.entry_trigger is not None
            entry_at_open = (
                entry_row["Open"] <= contract.entry_trigger
                if is_long
                else entry_row["Open"] >= contract.entry_trigger
            )
            close_beyond_obstacle = (
                entry_row["Close"] >= contract.first_obstacle
                if is_long
                else entry_row["Close"] <= contract.first_obstacle
            )
            if (
                contract.order_branch == "stop_confirmation"
                or entry_at_open
                or close_beyond_obstacle
            ):
                obstacle_hit = True
            elif not obstacle_hit:
                entry_obstacle_unknown = True
            if resolved_entry_exit == "stop":
                entry_obstacle_unknown = True

    commission_paid = float(trade["Commission"])
    net_pnl = float(trade["PnL"])
    gross_pnl = net_pnl + commission_paid

    if ambiguous_date is not None:
        exit_reason = "ambiguous_intrabar_stop_target"
        trade_result = "pending"
        path_result = "ambiguous"
        realized_r: float | None = None
        evidence_status = "excluded_ambiguous"
    elif entry_fill_unresolved:
        exit_reason = "unresolved_entry_bar_protective_fill"
        trade_result = "pending"
        path_result = "unresolved-entry-bar-protective-fill"
        realized_r = None
        evidence_status = "excluded_entry_bar_fill"
    elif time_exit_executed:
        exit_reason = "time_exit"
        path_result = "time_exit"
        realized_r = net_pnl / risk_per_unit
        trade_result = _label_realized_r(realized_r)
        evidence_status = "comparable"
    elif time_exit_submitted or protective_exit_reason == "data_end":
        exit_reason = "data_end"
        path_result = "incomplete-horizon"
        trade_result = "pending"
        realized_r = None
        evidence_status = "excluded_incomplete_horizon"
    else:
        exit_reason = protective_exit_reason
        if exit_reason == "target":
            path_result = "target-reached"
        elif obstacle_hit and not entry_obstacle_unknown:
            path_result = "first-obstacle-reached"
        elif exit_reason == "stop":
            path_result = "invalidated"
        else:
            path_result = exit_reason
        realized_r = net_pnl / risk_per_unit
        trade_result = _label_realized_r(realized_r)
        evidence_status = "comparable"

    space_r = (
        (contract.first_obstacle - entry_price) / risk_per_unit
        if is_long
        else (entry_price - contract.first_obstacle) / risk_per_unit
    )
    if (
        _normalise_space_status(contract.space_status) in _STRICT_SPACE_STATUSES
        and space_r < 1.0 - _R_TOLERANCE
    ):
        trade_result = "pending"
        realized_r = None
        evidence_status = "excluded_actual_space"
        exit_reason = "actual-fill-space-below-frozen-minimum"
        path_result = "reprice-required"

    result = _base_result(contract, fill_status="filled", reason=exit_reason)
    result.update(
        {
            "gap_through": bool(opportunity["gap_through"]),
            "gap_adjustment": (
                "accepted_open"
                if opportunity["gap_through"] and contract.gap_policy == "accept_open"
                else "flag_only"
                if opportunity["gap_through"]
                else "none"
            ),
            "entry_date": _normalise_date_index(trade["EntryTime"]).strftime("%Y-%m-%d"),
            "entry_price": entry_price,
            "exit_date": _normalise_date_index(trade["ExitTime"]).strftime("%Y-%m-%d"),
            "exit_price": exit_price,
            "exit_reason": exit_reason,
            "path_result": path_result,
            "trade_result": trade_result,
            "evidence_status": evidence_status,
            "win_rate_eligible": "yes" if trade_result in TRADE_RESULTS else "no",
            "ambiguous_intrabar": "yes" if ambiguous_date is not None else "no",
            "ambiguous_bar": (
                ambiguous_date.strftime("%Y-%m-%d") if ambiguous_date is not None else None
            ),
            "first_obstacle_hit": (
                "unknown"
                if ((ambiguous_date is not None or entry_fill_unresolved) and obstacle_hit)
                or entry_obstacle_unknown
                else "yes"
                if obstacle_hit
                else "no"
            ),
            "space_to_first_obstacle_R": space_r,
            "space_gate": _space_gate(space_r),
            "risk_per_unit": risk_per_unit,
            "gross_pnl": gross_pnl,
            "net_pnl": net_pnl,
            "commission_paid": commission_paid,
            "realized_R": realized_r,
            "bars_held": exit_bar - entry_bar,
            "engine_warnings": " | ".join(str(item.message) for item in captured_warnings),
        }
    )
    return result


def run_contract(
    contract: BacktestContract,
    prices: pd.DataFrame,
    *,
    commission: float = 0.0,
    spread: float = 0.0,
    cash: float = 1_000_000.0,
) -> dict[str, Any]:
    """Replay one frozen contract and return one auditable result row."""

    _validate_run_params(commission=commission, spread=spread, cash=cash)
    validate_contract(contract)
    eligibility = _contract_eligibility(contract)
    if eligibility == "observation_only":
        return _base_result(
            contract, fill_status="not-traded", reason="h-l-ema-slope-gate-failed"
        )
    if eligibility == "pending":
        return _base_result(
            contract, fill_status="unproven", reason="h-l-ema-slope-gate-pending"
        )
    symbol_prices = _slice_symbol_prices(prices, contract.symbol)
    return _run_contract_with_symbol_prices(
        contract,
        symbol_prices,
        commission=commission,
        spread=spread,
        cash=cash,
    )


def run_contracts(
    contracts: Iterable[BacktestContract],
    prices: pd.DataFrame,
    *,
    commission: float = 0.0,
    spread: float = 0.0,
    cash: float = 1_000_000.0,
) -> list[dict[str, Any]]:
    """Replay a batch of contracts, partitioning prices by symbol once."""

    contract_list = list(contracts)
    if not contract_list:
        return []
    _validate_run_params(commission=commission, spread=spread, cash=cash)
    prices_by_symbol: dict[str, pd.DataFrame] = {}
    if prices is not None and "Symbol" in prices.columns:
        needed_symbols = {contract.symbol for contract in contract_list}
        for symbol, group in prices.groupby("Symbol", sort=False):
            if symbol in needed_symbols:
                sliced = group.drop(columns=["Symbol"])
                prices_by_symbol[str(symbol)] = (
                    sliced if sliced.index.is_monotonic_increasing else sliced.sort_index()
                )
    return [
        _run_contract_with_symbol_prices(
            contract,
            prices_by_symbol.get(contract.symbol, pd.DataFrame()),
            commission=commission,
            spread=spread,
            cash=cash,
        )
        for contract in contract_list
    ]
