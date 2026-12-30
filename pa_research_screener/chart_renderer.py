"""Outcome-hidden review chart renderer and post-selection annotated chart renderer."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from pa_research_backtest._fs import sha256_bytes
from pa_research_screener.data_loader import slice_as_of
from pa_research_screener.features import compute_ema
from pa_research_screener.models import ScreenedCandidate
from pa_research_screener.multi_timeframe import resample_daily_to_weekly_causal


_UP_COLOR = "#17823b"
_DOWN_COLOR = "#c23b3b"
_EMA_COLORS = {20: "#1f77b4", 50: "#ff8c00", 200: "#6a3d9a"}


def _tick_positions(bar_count: int, maximum: int = 9) -> list[int]:
    if bar_count <= 0:
        return []
    count = min(maximum, bar_count)
    return sorted(
        {round(index * (bar_count - 1) / max(1, count - 1)) for index in range(count)}
    )


def _set_ticks(axis: plt.Axes, dates: Sequence[pd.Timestamp], *, identity_hidden: bool) -> None:
    count = len(dates)
    if count == 0:
        return
    positions = _tick_positions(count, 9)
    axis.set_xticks(positions)
    if identity_hidden:
        labels = ["T0" if idx == count - 1 else f"T-{count - 1 - idx}" for idx in positions]
        axis.set_xticklabels(labels, rotation=0, ha="center")
    else:
        labels = [pd.Timestamp(dates[idx]).strftime("%Y-%m-%d") for idx in positions]
        axis.set_xticklabels(labels, rotation=30, ha="right")


def _plot_candles(
    axis: plt.Axes,
    df: pd.DataFrame,
    ema_map: dict[int, np.ndarray],
) -> None:
    count = len(df)
    indices = np.arange(count, dtype=float)
    opens = df["Open"].to_numpy(dtype=float)
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)

    rising = closes >= opens
    bottoms = np.minimum(opens, closes)
    heights = np.maximum(np.abs(closes - opens), np.maximum(np.abs(closes), 1.0) * 0.00025)

    for mask, color in ((rising, _UP_COLOR), (~rising, _DOWN_COLOR)):
        if not np.any(mask):
            continue
        x = indices[mask]
        axis.vlines(x, lows[mask], highs[mask], color=color, linewidth=0.7, alpha=0.9)
        axis.bar(
            x,
            heights[mask],
            bottom=bottoms[mask],
            width=0.66,
            color=color,
            edgecolor=color,
            linewidth=0.45,
            alpha=0.9,
            align="center",
        )

    for period, values in ema_map.items():
        if values.size == count:
            axis.plot(indices, values, color=_EMA_COLORS[period], linewidth=1.05, label=f"EMA{period}")
    axis.grid(True, alpha=0.16)
    axis.legend(loc="upper left", ncol=3, fontsize=8, frameon=False)
    axis.set_ylabel("Price")


def _plot_volume(axis: plt.Axes, df: pd.DataFrame) -> None:
    opens = df["Open"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    volumes = df["Volume"].to_numpy(dtype=float)
    colors = [_UP_COLOR if c >= o else _DOWN_COLOR for o, c in zip(opens, closes)]
    axis.bar(range(len(df)), volumes, color=colors, width=0.68, alpha=0.55)
    axis.grid(True, alpha=0.12)
    axis.set_ylabel("Volume")
    axis.ticklabel_format(axis="y", style="sci", scilimits=(0, 0))


def render_review_chart(
    symbol: str,
    full_bars: pd.DataFrame,
    as_of_date: str | pd.Timestamp,
    output_path: str | Path,
    *,
    daily_window: int = 504,
    local_window: int = 120,
    identity_hidden: bool = False,
    include_weekly_panel: bool = False,
    weekly_window: int = 104,
) -> str:
    """Render an outcome-hidden Daily (or Weekly+Daily) PNG strictly <= as_of_date.

    Returns the lowercase SHA-256 hex digest of the written PNG bytes.
    """
    context = slice_as_of(full_bars, as_of_date)
    if context.empty:
        raise ValueError(f"{symbol}: no bars available on or before {as_of_date}")

    closes = context["Close"].to_numpy(dtype=float)
    full_emas = {period: compute_ema(closes, period) for period in (20, 50, 200)}

    d_start = max(0, len(context) - daily_window)
    l_start = max(0, len(context) - local_window)
    daily_df = context.iloc[d_start:]
    local_df = context.iloc[l_start:]
    daily_emas = {p: vals[d_start:] for p, vals in full_emas.items()}
    local_emas = {p: vals[l_start:] for p, vals in full_emas.items()}

    weekly_df = pd.DataFrame()
    weekly_emas: dict[int, np.ndarray] = {}
    is_partial_week = False
    if include_weekly_panel:
        weekly_full, is_partial_week = resample_daily_to_weekly_causal(context, as_of_date)
        if len(weekly_full) >= 4:
            w_closes = weekly_full["Close"].to_numpy(dtype=float)
            w_full_emas = {p: compute_ema(w_closes, p) for p in (20, 50)}
            w_start = max(0, len(weekly_full) - weekly_window)
            weekly_df = weekly_full.iloc[w_start:]
            weekly_emas = {p: vals[w_start:] for p, vals in w_full_emas.items()}

    cutoff_str = pd.Timestamp(context.index[-1]).strftime("%Y-%m-%d")
    heading = (
        f"BLIND-REVIEW | {'Weekly+Daily' if not weekly_df.empty else 'Daily'} | identity & dates hidden | outcome hidden"
        if identity_hidden
        else f"{symbol} | {'Weekly+Daily' if not weekly_df.empty else 'Daily'} cutoff {cutoff_str} | outcome hidden"
    )

    if not weekly_df.empty:
        fig = plt.figure(figsize=(16, 13.5), dpi=130, layout="constrained")
        grid = fig.add_gridspec(6, 1, height_ratios=(3.0, 0.75, 3.4, 0.8, 3.4, 0.8), hspace=0.08)
        ax_wp = fig.add_subplot(grid[0, 0])
        ax_wv = fig.add_subplot(grid[1, 0], sharex=ax_wp)
        ax_dp = fig.add_subplot(grid[2, 0])
        ax_dv = fig.add_subplot(grid[3, 0], sharex=ax_dp)
        ax_lp = fig.add_subplot(grid[4, 0])
        ax_lv = fig.add_subplot(grid[5, 0], sharex=ax_lp)

        _plot_candles(ax_wp, weekly_df, weekly_emas)
        _plot_volume(ax_wv, weekly_df)
        _plot_candles(ax_dp, daily_df, daily_emas)
        _plot_volume(ax_dv, daily_df)
        _plot_candles(ax_lp, local_df, local_emas)
        _plot_volume(ax_lv, local_df)

        partial_tag = " (last week partial)" if is_partial_week else ""
        ax_wp.set_title(
            f"{heading}\nTop: Weekly ({len(weekly_df)} bars{partial_tag}); Middle: Daily ({len(daily_df)} bars); Bottom: Local Daily ({len(local_df)} bars)",
            fontsize=11,
        )
        plt.setp(ax_wp.get_xticklabels(), visible=False)
        plt.setp(ax_dp.get_xticklabels(), visible=False)
        plt.setp(ax_lp.get_xticklabels(), visible=False)
        _set_ticks(ax_wv, list(weekly_df.index), identity_hidden=identity_hidden)
        _set_ticks(ax_dv, list(daily_df.index), identity_hidden=identity_hidden)
        _set_ticks(ax_lv, list(local_df.index), identity_hidden=identity_hidden)
        ax_wv.set_xlabel("Causal Weekly bars (higher-timeframe context)")
        ax_dv.set_xlabel("Completed Daily bars (context window)")
        ax_lv.set_xlabel("Completed Daily bars (local detail; no pattern/outcome annotation)")
    else:
        fig = plt.figure(figsize=(16, 10), dpi=130, layout="constrained")
        grid = fig.add_gridspec(4, 1, height_ratios=(3.8, 0.9, 3.8, 0.9), hspace=0.08)
        ax_dp = fig.add_subplot(grid[0, 0])
        ax_dv = fig.add_subplot(grid[1, 0], sharex=ax_dp)
        ax_lp = fig.add_subplot(grid[2, 0])
        ax_lv = fig.add_subplot(grid[3, 0], sharex=ax_lp)

        _plot_candles(ax_dp, daily_df, daily_emas)
        _plot_volume(ax_dv, daily_df)
        _plot_candles(ax_lp, local_df, local_emas)
        _plot_volume(ax_lv, local_df)

        ax_dp.set_title(
            f"{heading}\nTop: last {len(daily_df)} completed bars; Bottom: last {len(local_df)} completed bars",
            fontsize=11,
        )
        plt.setp(ax_dp.get_xticklabels(), visible=False)
        plt.setp(ax_lp.get_xticklabels(), visible=False)
        _set_ticks(ax_dv, list(daily_df.index), identity_hidden=identity_hidden)
        _set_ticks(ax_lv, list(local_df.index), identity_hidden=identity_hidden)
        ax_dv.set_xlabel("Completed Daily bars (context window)")
        ax_lv.set_xlabel("Completed Daily bars (local detail; no pattern/outcome annotation)")

    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        buf = BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight")
        png_bytes = buf.getvalue()
        dest.write_bytes(png_bytes)
        return sha256_bytes(png_bytes)
    finally:
        plt.close(fig)


def render_annotated_chart(
    candidate: ScreenedCandidate,
    full_bars: pd.DataFrame,
    output_path: str | Path,
    *,
    local_window: int = 90,
) -> str:
    """Render a post-selection annotated Daily chart (still strictly <= as_of_date)."""
    context = slice_as_of(full_bars, candidate.as_of_date)
    if context.empty:
        raise ValueError(f"{candidate.symbol}: no bars available <= {candidate.as_of_date}")

    closes = context["Close"].to_numpy(dtype=float)
    full_emas = {period: compute_ema(closes, period) for period in (20, 50, 200)}
    l_start = max(0, len(context) - local_window)
    local_df = context.iloc[l_start:]
    local_emas = {p: vals[l_start:] for p, vals in full_emas.items()}

    fig = plt.figure(figsize=(15, 7.5), dpi=130, layout="constrained")
    grid = fig.add_gridspec(2, 1, height_ratios=(4.0, 1.0), hspace=0.08)
    ax_p = fig.add_subplot(grid[0, 0])
    ax_v = fig.add_subplot(grid[1, 0], sharex=ax_p)

    _plot_candles(ax_p, local_df, local_emas)
    _plot_volume(ax_v, local_df)

    geom = candidate.geometry
    last_x = len(local_df) - 1
    if geom is not None:
        line_specs = [
            (geom.entry_trigger or geom.entry_reference, "#0b5394", "--", f"Entry {geom.entry_trigger or geom.entry_reference:.2f}"),
            (geom.structural_stop, "#b71c1c", "--", f"Stop {geom.structural_stop:.2f}"),
            (geom.first_obstacle, "#e65100", ":", f"1st Obstacle {geom.first_obstacle:.2f} ({geom.pre_entry_space_R:.2f}R)"),
            (geom.target_price, "#1b5e20", "-.", f"Target {geom.target_price:.2f} ({geom.rough_R_R:.1f}R)"),
        ]
        for price, color, style, label in line_specs:
            ax_p.axhline(price, color=color, linestyle=style, linewidth=1.2, alpha=0.85)
            ax_p.text(
                max(0, last_x - 1),
                price,
                f"  {label}",
                color=color,
                fontsize=8.5,
                va="bottom" if candidate.review.direction == "long" else "top",
                ha="left",
                bbox={"facecolor": "white", "alpha": 0.72, "edgecolor": "none", "pad": 1.0},
            )
        ax_p.set_xlim(-1, last_x + max(10, int(len(local_df) * 0.16)))

    sig_x = max(0, last_x + candidate.review.signal_bar_offset)
    ax_p.axvline(sig_x, color="#455a64", linestyle=":", linewidth=0.9, alpha=0.65)

    space_txt = f"{geom.pre_entry_space_R:.2f}R ({geom.space_status})" if geom else "n/a"
    ax_p.set_title(
        f"{candidate.symbol} | {candidate.as_of_date} | {candidate.review.primary_pattern}"
        f" ({candidate.review.internal_label}) | {candidate.review.direction.upper()} | "
        f"Decision: {candidate.decision} | Space: {space_txt} | Source: {candidate.review.label_source}",
        fontsize=10.5,
    )
    plt.setp(ax_p.get_xticklabels(), visible=False)
    _set_ticks(ax_v, list(local_df.index), identity_hidden=False)
    ax_v.set_xlabel("Annotated pre-entry Daily chart (strictly <= as_of_date; future bars hidden)")

    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        buf = BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight")
        png_bytes = buf.getvalue()
        dest.write_bytes(png_bytes)
        return sha256_bytes(png_bytes)
    finally:
        plt.close(fig)
