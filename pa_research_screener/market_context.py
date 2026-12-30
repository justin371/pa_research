"""Causal market (SPY/QQQ/IWM) and sector ETF regime analyzer for automated background gates."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Mapping

import numpy as np
import pandas as pd

from pa_research_screener.data_loader import slice_as_of
from pa_research_screener.features import (
    classify_ema_slope,
    classify_market_cycle,
    compute_atr,
    compute_ema,
    compute_overlap_ratio,
)
from pa_research_screener.models import SymbolMetadata
from pa_research_screener.universe import (
    ALL_CONTEXT_ETFS,
    MARKET_BENCHMARK_ETFS,
    get_symbol_sector,
)


@dataclass(frozen=True)
class BenchmarkRegime:
    """Strictly causal Daily technical state of one market or sector ETF <= as_of_date."""

    symbol: str
    as_of_date: str
    close: float
    ret_5d_pct: float
    ret_20d_pct: float
    ema20: float
    ema50: float
    ema20_slope: str
    ema50_slope: str
    market_cycle: str
    directional_bias: str  # "bullish" | "bearish" | "neutral"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def analyze_etf_regime(
    symbol: str,
    full_bars: pd.DataFrame,
    as_of_date: str | pd.Timestamp,
) -> BenchmarkRegime | None:
    """Compute causal Daily regime for one benchmark/sector ETF strictly <= as_of_date."""
    bars = slice_as_of(full_bars, as_of_date)
    if len(bars) < 25:
        return None
    closes = bars["Close"].to_numpy(dtype=float)
    ema20 = compute_ema(closes, 20)
    ema50 = compute_ema(closes, 50)
    atr14 = compute_atr(bars, 14)
    latest_atr = float(atr14[-1]) if atr14.size else 0.0
    s20 = classify_ema_slope(ema20, latest_atr, lookback=5, min_bars=20)
    s50 = classify_ema_slope(ema50, latest_atr, lookback=5, min_bars=min(50, len(bars)))
    overlap = compute_overlap_ratio(bars, 20)
    cycle = classify_market_cycle(
        bars,
        ema20=ema20,
        ema50=ema50,
        ema20_slope=s20,
        ema50_slope=s50,
        overlap_ratio_20=overlap,
        atr14=latest_atr,
    )
    latest_c = float(closes[-1])
    ret_5 = ((latest_c / float(closes[-6])) - 1.0) * 100.0 if len(closes) >= 6 else 0.0
    ret_20 = ((latest_c / float(closes[-21])) - 1.0) * 100.0 if len(closes) >= 21 else 0.0

    if cycle in {"strong_bull_trend", "broad_bull_channel"} or (
        s20 == "up" and latest_c > float(ema20[-1]) and latest_c > float(ema50[-1])
    ):
        bias = "bullish"
    elif cycle in {"strong_bear_trend", "broad_bear_channel"} or (
        s20 == "down" and latest_c < float(ema20[-1]) and latest_c < float(ema50[-1])
    ):
        bias = "bearish"
    else:
        bias = "neutral"

    return BenchmarkRegime(
        symbol=symbol.strip().upper(),
        as_of_date=pd.Timestamp(bars.index[-1]).strftime("%Y-%m-%d"),
        close=round(latest_c, 4),
        ret_5d_pct=round(ret_5, 2),
        ret_20d_pct=round(ret_20, 2),
        ema20=round(float(ema20[-1]), 4),
        ema50=round(float(ema50[-1]), 4),
        ema20_slope=s20,
        ema50_slope=s50,
        market_cycle=cycle,
        directional_bias=bias,
    )


def compute_market_and_sector_regimes(
    universe: Mapping[str, pd.DataFrame],
    as_of_date: str | pd.Timestamp,
) -> dict[str, Any]:
    """Compute causal market (SPY/QQQ/IWM) and sector ETF regimes from available bars."""
    etf_regimes: dict[str, BenchmarkRegime] = {}
    for etf in ALL_CONTEXT_ETFS:
        bars = universe.get(etf)
        if bars is None or bars.empty:
            continue
        reg = analyze_etf_regime(etf, bars, as_of_date)
        if reg is not None:
            etf_regimes[etf] = reg

    bench_biases = [
        etf_regimes[b].directional_bias for b in MARKET_BENCHMARK_ETFS if b in etf_regimes
    ]
    if not bench_biases:
        overall_bias = "unknown"
        permission = "unknown"
    elif all(b == "bullish" for b in bench_biases):
        overall_bias = "bullish"
        permission = "long_preferred"
    elif all(b == "bearish" for b in bench_biases):
        overall_bias = "bearish"
        permission = "short_preferred"
    elif bench_biases.count("bullish") >= 2:
        overall_bias = "bullish"
        permission = "both_allowed_long_tilt"
    elif bench_biases.count("bearish") >= 2:
        overall_bias = "bearish"
        permission = "both_allowed_short_tilt"
    else:
        overall_bias = "neutral"
        permission = "both_allowed"

    return {
        "as_of_date": pd.Timestamp(as_of_date).strftime("%Y-%m-%d"),
        "overall_market_bias": overall_bias,
        "permission": permission,
        "benchmarks": {
            b: etf_regimes[b].to_dict() for b in MARKET_BENCHMARK_ETFS if b in etf_regimes
        },
        "sectors": {
            etf: reg.to_dict()
            for etf, reg in sorted(etf_regimes.items())
            if etf not in MARKET_BENCHMARK_ETFS
        },
        "_regime_objects": etf_regimes,
    }


def _bias_to_state(bias: str) -> str:
    if bias == "bullish":
        return "bullish"
    if bias == "bearish":
        return "bearish"
    if bias == "neutral":
        return "mixed"
    return "unknown"


def alignment_for_direction(regime_bias: str, direction: str) -> str:
    """Map directional ETF bias ('bullish'/'bearish'/'neutral') vs trade direction."""
    b = regime_bias.strip().lower()
    d = direction.strip().lower()
    if d not in {"long", "short"} or b in {"", "unknown"}:
        return "unknown"
    if b in {"neutral", "mixed"}:
        return "mixed"
    if (d == "long" and b == "bullish") or (d == "short" and b == "bearish"):
        return "aligned"
    return "counter"


def enrich_metadata_with_context(
    symbols: list[str],
    base_metadata: Mapping[str, SymbolMetadata],
    context_summary: Mapping[str, Any],
) -> dict[str, SymbolMetadata]:
    """Attach sector name, market_state, and sector_state onto SymbolMetadata."""
    etf_map: Mapping[str, BenchmarkRegime] = context_summary.get("_regime_objects") or {}
    market_bias = str(context_summary.get("overall_market_bias", "unknown"))
    market_state_label = _bias_to_state(market_bias)

    enriched: dict[str, SymbolMetadata] = {}
    for sym in symbols:
        clean_sym = sym.strip().upper()
        existing = base_metadata.get(clean_sym) or SymbolMetadata(symbol=clean_sym)
        sector_name, sector_etf = get_symbol_sector(clean_sym)
        resolved_sector = existing.sector if existing.sector != "unknown" else sector_name
        sec_reg = etf_map.get(sector_etf) if sector_etf else None
        sec_state_label = (
            _bias_to_state(sec_reg.directional_bias)
            if sec_reg is not None
            else existing.sector_state
        )
        enriched[clean_sym] = SymbolMetadata(
            symbol=clean_sym,
            market_cap_usd=existing.market_cap_usd,
            market_cap_as_of=existing.market_cap_as_of,
            market_cap_source=existing.market_cap_source,
            next_earnings_date=existing.next_earnings_date,
            earnings_within_3_sessions=existing.earnings_within_3_sessions,
            sector=resolved_sector,
            sector_state=sec_state_label,
            market_state=market_state_label if market_state_label != "unknown" else existing.market_state,
            event_context=existing.event_context,
        )
    return enriched
