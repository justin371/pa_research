"""Structured JSON, Markdown report, annotated PNG, and replay CSV exporter."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from pa_research_screener.chart_renderer import render_annotated_chart
from pa_research_screener.models import AiReplayContract, SCREENER_VERSION, ScreenedCandidate
from pa_research_screener.selector import candidates_to_replay_contracts


def write_replay_contracts_csv(
    path: str | Path, contracts: Sequence[AiReplayContract]
) -> Path:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "sample_id",
        "symbol",
        "decision_date",
        "direction",
        "primary_pattern",
        "internal_label",
        "market_cycle",
        "order_branch",
        "entry_trigger",
        "structural_stop",
        "first_obstacle",
        "target_price",
        "max_hold_bars",
        "gap_policy",
        "label_source",
        "reviewer_id",
        "daily_context_window",
        "event_context",
        "lineage_id",
        "daily_ema20_slope",
        "daily_ema50_slope",
        "h_l_ema_slope_gate",
        "meta_confluence",
        "meta_zone",
        "meta_components",
        "pre_entry_space_R",
        "space_status",
        "chart_sha256",
        "confidence",
    ]
    with dest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for item in contracts:
            row = item.to_dict()
            if row["entry_trigger"] is None:
                row["entry_trigger"] = ""
            writer.writerow(row)
    return dest


def _render_markdown_report(
    *,
    as_of_date: str,
    selected: Sequence[ScreenedCandidate],
    all_evaluated: Sequence[ScreenedCandidate],
    summary_counts: Mapping[str, int],
    strategy_profile_name: str = "default",
    risk_per_trade_pct: float = 0.01,
    account_equity_usd: float = 100_000.0,
    max_hold_bars: int = 15,
) -> str:
    lines: list[str] = [
        f"# Al Brooks PA 日线选股报告（{as_of_date}）",
        "",
        "> 研究用途说明：`pa_research_screener` 仅输出事前视觉/量化研究候选，不构成生产交易授权，不连接 Execution Agent；"
        "主观置信度（`confidence`）不等于统计验证胜率。",
        "",
        "## 1. 批次摘要",
        "",
        f"- **截止日期 (`as_of_date`)**：`{as_of_date}` | **策略预设**：`{strategy_profile_name}` | **最大持仓周期**：`{max_hold_bars}` 交易日",
        f"- **评估总数**：`{summary_counts['total_evaluated']}`",
        f"- **入选候选 (`actionable`)**：`{summary_counts['actionable']}`",
        f"- **结构有效但闸门否决 (`valid_no_trade`)**：`{summary_counts['valid_no_trade']}`",
        f"- **仅观察 (`observation_only`)**：`{summary_counts['observation_only']}`",
        f"- **排除 (`rejected`)**：`{summary_counts['rejected']}`",
        "",
        "## 2. 精选候选总表与风控仓位速查（Top Actionable）",
        "",
    ]
    if not selected:
        lines.append("本次无同时通过全部硬闸门的标的（宁缺毋滥，不凑数）。")
        lines.append("")
    else:
        risk_budget_usd = account_equity_usd * risk_per_trade_pct
        lines.append(
            f"> 研究仓位速查基准：假设模拟组合 `${account_equity_usd:,.0f}` × 单笔风险 `{risk_per_trade_pct*100:.1f}%` (`${risk_budget_usd:,.0f}` / 1R，上限单票 `20%` 名义仓位)。"
        )
        lines.append("")
        lines.append(
            "| Rank | Symbol | Pattern | Dir | Weekly/Macro | Entry | Stop | 1R | +1R Level | Target | Space | Ref Shares | Score | TradingView |"
        )
        lines.append(
            "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"
        )
        for idx, cand in enumerate(selected, start=1):
            g = cand.geometry
            entry_num = (
                g.entry_trigger
                if (g and g.entry_trigger is not None)
                else g.entry_reference
                if g
                else None
            )
            entry_val = f"{entry_num:.2f}" if entry_num is not None else "n/a"
            stop_val = f"{g.structural_stop:.2f}" if g else "n/a"
            r_val = f"{g.risk_per_unit:.2f}" if g else "n/a"
            if g and entry_num is not None:
                plus_1r = (
                    entry_num + g.risk_per_unit
                    if cand.review.direction == "long"
                    else max(0.01, entry_num - g.risk_per_unit)
                )
                plus_1r_val = f"{plus_1r:.2f}"
                qty_r = int(risk_budget_usd // max(g.risk_per_unit, 1e-6))
                qty_cap = int((account_equity_usd * 0.20) // max(entry_num, 1e-6))
                ref_shares = f"{min(qty_r, qty_cap)}"
            else:
                plus_1r_val = "n/a"
                ref_shares = "n/a"
            space_val = f"{g.pre_entry_space_R:.2f}R" if g else "n/a"
            tgt_val = f"{g.target_price:.2f}" if g else "n/a"
            wm_val = f"`{cand.quant.mtf_alignment}`/`{cand.quant.metadata.market_state}`"
            tv_link = f"[Chart](https://www.tradingview.com/chart/?symbol={cand.symbol})"
            lines.append(
                f"| {idx} | **{cand.symbol}** | `{cand.review.primary_pattern}` ({cand.review.internal_label}) | "
                f"`{cand.review.direction}` | {wm_val} | {entry_val} | {stop_val} | {r_val} | "
                f"{plus_1r_val} | {tgt_val} | {space_val} | {ref_shares} | {cand.rank_score:.3f} | {tv_link} |"
            )
        lines.append("")

        lines.append("## 3. 逐票 Brooks 视觉推理与精确风控几何")
        lines.append("")
        for idx, cand in enumerate(selected, start=1):
            g = cand.geometry
            lines.append(
                f"### {idx}. {cand.symbol} — `{cand.review.primary_pattern}` ({cand.review.internal_label} / {cand.review.direction})"
            )
            lines.append("")
            lines.append(f"- **Lineage ID**：`{cand.lineage_id}` | **Context**：`{cand.quant.daily_context_window}` ({cand.quant.bar_count} bars) | **20D 均成交额**：`${cand.quant.avg_20d_dollar_volume_usd:,.0f}`")
            lines.append(f"- **市场周期与均线**：`{cand.review.market_cycle}`；EMA20/50 斜率 `{cand.quant.ema20_slope}/{cand.quant.ema50_slope}`；H/L EMA 闸门 `{cand.h_l_ema_slope_gate}`")
            if g is not None:
                lines.append(
                    f"- **精确 OHLC 几何**：入场 `{g.entry_trigger if g.entry_trigger is not None else g.entry_reference:.2f}` (`{cand.review.order_branch}`)，"
                    f"结构止损 `{g.structural_stop:.2f}` (1R=`{g.risk_per_unit:.2f}`)，"
                    f"第一独立障碍 `{g.first_obstacle:.2f}` (`{g.first_obstacle_label}`, 空间 `{g.pre_entry_space_R:.2f}R` / `{g.space_status}`)，"
                    f"目标位 `{g.target_price:.2f}` (`{g.rough_R_R:.2f}R`)"
                )
                if g.meta_components:
                    lines.append(f"- **META 共振**：`{g.meta_confluence}`（组件：`{', '.join(g.meta_components)}`）")
            lines.append(f"- **视觉证据**：{cand.review.visual_evidence}")
            lines.append(f"- **竞争解释（反证）**：{cand.review.competing_hypothesis}")
            lines.append(f"- **失效条件**：{cand.review.invalidation_condition}")
            if cand.review.brooks_comparison:
                lines.append(f"- **Brooks 参考例对比**：{cand.review.brooks_comparison}")
            if cand.annotated_chart_path:
                lines.append(f"- **标注复核图**：`{cand.annotated_chart_path}`")
            lines.append("")

    non_actionable = [c for c in all_evaluated if c.decision != "actionable"]
    if non_actionable:
        lines.append("## 4. 未入选标的审计（`valid_no_trade` / `observation_only` / `rejected`）")
        lines.append("")
        lines.append("| Symbol | Pattern | Dir | Decision | Space (R) | Reasons |")
        lines.append("| --- | --- | --- | --- | ---: | --- |")
        for cand in non_actionable:
            sp = f"{cand.geometry.pre_entry_space_R:.2f}R" if cand.geometry else "n/a"
            reasons_txt = "; ".join(cand.decision_reasons)
            lines.append(
                f"| {cand.symbol} | `{cand.review.primary_pattern}` | `{cand.review.direction}` | "
                f"`{cand.decision}` | {sp} | {reasons_txt} |"
            )
        lines.append("")

    return "\n".join(lines)


def export_selection_bundle(
    *,
    as_of_date: str,
    universe: Mapping[str, pd.DataFrame],
    selected: Sequence[ScreenedCandidate],
    all_evaluated: Sequence[ScreenedCandidate],
    output_dir: str | Path,
    render_charts: bool = True,
    max_hold_bars: int = 15,
    gap_policy: str = "skip",
    strategy_profile_name: str = "default",
    risk_per_trade_pct: float = 0.01,
    account_equity_usd: float = 100_000.0,
) -> dict[str, Any]:
    """Write candidates.json, selection_report.md, annotated PNGs, and ai_replay_contracts.csv."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    annotated_dir = out_root / "annotated"

    updated_selected: list[ScreenedCandidate] = []
    annotated_path_map: dict[str, str] = {}
    if render_charts:
        for cand in selected:
            bars = universe.get(cand.symbol)
            if bars is None:
                updated_selected.append(cand)
                continue
            png_path = annotated_dir / f"{cand.symbol}_{cand.as_of_date}_{cand.review.primary_pattern}.png"
            render_annotated_chart(cand, bars, png_path)
            rel_path = str(png_path.relative_to(out_root)).replace("\\", "/")
            annotated_path_map[cand.sample_id] = rel_path
            updated_selected.append(
                ScreenedCandidate(
                    sample_id=cand.sample_id,
                    symbol=cand.symbol,
                    as_of_date=cand.as_of_date,
                    lineage_id=cand.lineage_id,
                    decision=cand.decision,
                    decision_reasons=cand.decision_reasons,
                    rank_score=cand.rank_score,
                    h_l_ema_slope_gate=cand.h_l_ema_slope_gate,
                    quant=cand.quant,
                    review=cand.review,
                    geometry=cand.geometry,
                    review_chart_path=cand.review_chart_path,
                    annotated_chart_path=rel_path,
                )
            )
    else:
        updated_selected = list(selected)

    updated_all = [
        ScreenedCandidate(
            sample_id=cand.sample_id,
            symbol=cand.symbol,
            as_of_date=cand.as_of_date,
            lineage_id=cand.lineage_id,
            decision=cand.decision,
            decision_reasons=cand.decision_reasons,
            rank_score=cand.rank_score,
            h_l_ema_slope_gate=cand.h_l_ema_slope_gate,
            quant=cand.quant,
            review=cand.review,
            geometry=cand.geometry,
            review_chart_path=cand.review_chart_path,
            annotated_chart_path=annotated_path_map.get(cand.sample_id, cand.annotated_chart_path),
        )
        for cand in all_evaluated
    ]

    summary_counts = {
        "total_evaluated": len(updated_all),
        "actionable": len(updated_selected),
        "valid_no_trade": sum(1 for c in updated_all if c.decision == "valid_no_trade"),
        "observation_only": sum(1 for c in updated_all if c.decision == "observation_only"),
        "rejected": sum(1 for c in updated_all if c.decision == "rejected"),
    }

    candidates_json_path = out_root / "candidates.json"
    payload = {
        "screener_version": SCREENER_VERSION,
        "as_of_date": as_of_date,
        "summary_counts": summary_counts,
        "selected": [c.to_dict() for c in updated_selected],
        "all_evaluated": [c.to_dict() for c in updated_all],
    }
    candidates_json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    report_md_path = out_root / "selection_report.md"
    report_md_path.write_text(
        _render_markdown_report(
            as_of_date=as_of_date,
            selected=updated_selected,
            all_evaluated=updated_all,
            summary_counts=summary_counts,
            strategy_profile_name=strategy_profile_name,
            risk_per_trade_pct=risk_per_trade_pct,
            account_equity_usd=account_equity_usd,
            max_hold_bars=max_hold_bars,
        ),
        encoding="utf-8",
    )

    replay_contracts = candidates_to_replay_contracts(
        updated_selected,
        max_hold_bars=max_hold_bars,
        gap_policy=gap_policy,
    )
    replay_csv_path = write_replay_contracts_csv(
        out_root / "ai_replay_contracts.csv", replay_contracts
    )

    return {
        "output_dir": str(out_root),
        "candidates_json": str(candidates_json_path),
        "selection_report_md": str(report_md_path),
        "ai_replay_contracts_csv": str(replay_csv_path),
        "annotated_charts": list(annotated_path_map.values()),
        "summary_counts": summary_counts,
    }
