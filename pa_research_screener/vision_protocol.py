"""Offline multimodal Vision Review protocol, validation, heuristic baseline, and CLI hook."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shlex
import subprocess
from typing import Any, Mapping, Sequence

import pandas as pd

from pa_research_screener.models import (
    MARKET_CYCLES,
    QuantSnapshot,
    SCREENER_VERSION,
    SUPPORTED_A_LEG_QUALITY,
    SUPPORTED_AI_LABEL_SOURCES,
    SUPPORTED_B_LEG_CLASS,
    SUPPORTED_DIRECTIONS,
    SUPPORTED_INTERNAL_LABELS,
    SUPPORTED_ORDER_BRANCHES,
    SUPPORTED_PRIMARY_PATTERNS,
    VisionReview,
)
from pa_research_screener.patterns_registry import PATTERN_SPEC_BY_CODE


VISION_REVIEW_SCHEMA: dict[str, Any] = {
    "description": "Strict schema for multimodal AI or baseline visual review output (vision_reviews.json).",
    "top_level_key": "reviews",
    "required_per_review": [
        "symbol",
        "as_of_date",
        "label_source",
        "reviewer_id",
        "chart_sha256",
        "market_cycle",
        "direction",
        "primary_pattern",
        "internal_label",
        "order_branch",
        "signal_bar_offset",
        "confidence",
        "visual_evidence",
        "competing_hypothesis",
        "invalidation_condition",
    ],
    "enums": {
        "label_source": list(SUPPORTED_AI_LABEL_SOURCES),
        "market_cycle": list(MARKET_CYCLES),
        "direction": list(SUPPORTED_DIRECTIONS),
        "primary_pattern": list(SUPPORTED_PRIMARY_PATTERNS),
        "internal_label": list(SUPPORTED_INTERNAL_LABELS),
        "order_branch": list(SUPPORTED_ORDER_BRANCHES),
        "a_leg_quality": list(SUPPORTED_A_LEG_QUALITY),
        "b_leg_class": list(SUPPORTED_B_LEG_CLASS),
    },
    "rules": [
        "Never use label_source='human_chart_review'; AI/automated reviews must record honest provenance.",
        "Always inspect the actual chart PNG before writing visual_evidence.",
        "Do not guess exact OHLC prices from pixels; use signal_bar_offset (0 = T0 cutoff bar, -1 = T-1) and optional rough zone hints.",
        "Always record a meaningful competing_hypothesis and concrete invalidation_condition.",
        "confidence is subjective visual clarity in [0, 1], never a validated win rate.",
    ],
}


def build_vision_prompt(snapshot: QuantSnapshot, chart_path: str) -> str:
    """Build a focused Al Brooks visual-review prompt for one pre-filtered chart."""
    hint_lines: list[str] = []
    checklists: list[str] = []
    seen_specs: set[str] = set()
    for hint in snapshot.pattern_hints[:3]:
        hint_lines.append(
            f"- {hint.pattern} ({hint.internal_label}, {hint.direction}, score={hint.score:.2f}): {hint.rationale}"
        )
        spec = PATTERN_SPEC_BY_CODE.get(hint.pattern)
        if spec and spec.code not in seen_specs:
            seen_specs.add(spec.code)
            checklists.append(f"[{spec.code} - {spec.name_zh}] " + "；".join(spec.vision_checklist))
    if not hint_lines:
        hint_lines.append("- (无量化粗筛形态锚点，请直接依据图表判断是否存在清晰的 Brooks 结构)")

    levels_summary = ", ".join(
        f"{lvl.label}={lvl.price:.2f} ({lvl.distance_atr:+.1f}ATR)"
        for lvl in snapshot.key_levels[:8]
    )
    checklist_block = "\n".join(checklists) if checklists else "按父级背景 -> 位置 -> 形态/计数 -> 竞争解释 -> 失效条件依次判读。"

    return (
        f"请直接查看日线图 `{chart_path}`（标的 {snapshot.symbol}，截止日 {snapshot.as_of_date}，无未来 K 线），"
        f"按 Al Brooks Price Action 框架输出结构化视觉评审 JSON：\n"
        f"1. 客观上下文摘要（仅供参考，以读图为准）：窗口={snapshot.daily_context_window} ({snapshot.bar_count} bars)，"
        f"Close={snapshot.close:.2f}，EMA20/50 斜率={snapshot.ema20_slope}/{snapshot.ema50_slope}，"
        f"近20根重叠率={snapshot.overlap_ratio_20:.2f}，60日区间分位={snapshot.tr_position_60:.0%}，"
        f"粗判周期={snapshot.market_cycle_hint}。\n"
        f"2. 因果关键位置参考：{levels_summary}\n"
        f"3. 量化粗筛线索（可否决或改判）：\n" + "\n".join(hint_lines) + "\n"
        f"4. 重点核查清单：\n{checklist_block}\n"
        f"5. 严格要求：不要靠像素猜测精确成交价（填写 signal_bar_offset 与可选 zone_hint，由程序贴合真实 OHLC）；"
        f"必须填写 competing_hypothesis（竞争解释）与 invalidation_condition（失效条件）；"
        f"若图形模糊、处于区间中部噪音或压力矛盾，请诚实给出 primary_pattern='NONE' 或 order_branch='observation_only'。"
    )


def build_vision_packet(
    *,
    as_of_date: str,
    price_source: str,
    items: Sequence[tuple[QuantSnapshot, str, str]],
    config_summary: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble the offline vision_packet.json payload."""
    entries: list[dict[str, Any]] = []
    for snapshot, chart_path, chart_sha256 in items:
        entries.append(
            {
                "symbol": snapshot.symbol,
                "as_of_date": snapshot.as_of_date,
                "chart_path": chart_path,
                "chart_sha256": chart_sha256,
                "quant_snapshot": snapshot.to_dict(),
                "prompt": build_vision_prompt(snapshot, chart_path),
            }
        )
    return {
        "screener_version": SCREENER_VERSION,
        "as_of_date": as_of_date,
        "price_source": price_source,
        "item_count": len(entries),
        "config": dict(config_summary),
        "response_schema": VISION_REVIEW_SCHEMA,
        "items": entries,
    }


def validate_vision_review(
    review: VisionReview,
    *,
    expected_chart_sha256: str | None = None,
    symbol_bars: pd.DataFrame | None = None,
) -> list[str]:
    """Validate provenance, enums, chart hash binding, and sanity of zone hints."""
    errors: list[str] = []
    if not review.symbol:
        errors.append("symbol is required")
    if not review.as_of_date:
        errors.append("as_of_date is required")
    if review.label_source == "human_chart_review":
        errors.append(
            "label_source='human_chart_review' is forbidden in AI/automated screener reviews"
        )
    elif review.label_source not in SUPPORTED_AI_LABEL_SOURCES:
        errors.append(
            f"label_source must be one of {list(SUPPORTED_AI_LABEL_SOURCES)}, got {review.label_source!r}"
        )
    if not review.reviewer_id:
        errors.append("reviewer_id is required")
    if expected_chart_sha256 and review.chart_sha256 != expected_chart_sha256.lower():
        errors.append(
            f"chart_sha256 mismatch: review has {review.chart_sha256!r}, expected {expected_chart_sha256!r}"
        )
    if review.market_cycle not in MARKET_CYCLES:
        errors.append(f"unsupported market_cycle: {review.market_cycle!r}")
    if review.direction not in SUPPORTED_DIRECTIONS:
        errors.append(f"unsupported direction: {review.direction!r}")
    if review.primary_pattern not in SUPPORTED_PRIMARY_PATTERNS:
        errors.append(f"unsupported primary_pattern: {review.primary_pattern!r}")
    if review.internal_label not in SUPPORTED_INTERNAL_LABELS:
        errors.append(f"unsupported internal_label: {review.internal_label!r}")
    if review.order_branch not in SUPPORTED_ORDER_BRANCHES:
        errors.append(f"unsupported order_branch: {review.order_branch!r}")
    if review.a_leg_quality not in SUPPORTED_A_LEG_QUALITY:
        errors.append(f"unsupported a_leg_quality: {review.a_leg_quality!r}")
    if review.b_leg_class not in SUPPORTED_B_LEG_CLASS:
        errors.append(f"unsupported b_leg_class: {review.b_leg_class!r}")
    if review.signal_bar_offset > 0 or review.signal_bar_offset < -10:
        errors.append(f"signal_bar_offset must be in [-10, 0], got {review.signal_bar_offset}")
    if not math.isfinite(review.confidence) or not (0.0 <= review.confidence <= 1.0):
        errors.append(f"confidence must be finite in [0, 1], got {review.confidence!r}")
    if review.primary_pattern != "NONE" and review.direction != "no_valid_direction":
        if not review.visual_evidence:
            errors.append("visual_evidence is required for non-NONE pattern reviews")
        if not review.competing_hypothesis:
            errors.append("competing_hypothesis is required for non-NONE pattern reviews")
        if not review.invalidation_condition:
            errors.append("invalidation_condition is required for non-NONE pattern reviews")

    if symbol_bars is not None and not symbol_bars.empty:
        recent = symbol_bars.iloc[-min(252, len(symbol_bars)) :]
        min_low = float(recent["Low"].min())
        max_high = float(recent["High"].max())
        for name, hint in (
            ("stop_zone_hint", review.stop_zone_hint),
            ("obstacle_zone_hint", review.obstacle_zone_hint),
        ):
            if hint is None:
                continue
            if not math.isfinite(hint) or hint <= 0:
                errors.append(f"{name} must be finite and positive")
            elif hint < min_low * 0.2 or hint > max_high * 3.0:
                errors.append(
                    f"{name}={hint} is wildly outside visible causal range [{min_low:.2f}, {max_high:.2f}]"
                )
    return errors


def load_vision_reviews(path: str | Path) -> list[VisionReview]:
    """Load VisionReview records from JSON (either {'reviews': [...]} or bare list)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("reviews")
    elif isinstance(raw, list):
        items = raw
    else:
        items = None
    if not isinstance(items, list):
        raise ValueError("vision reviews JSON must be a list or an object with a 'reviews' list")
    return [VisionReview.from_dict(item) for item in items]


def save_vision_reviews(path: str | Path, reviews: Sequence[VisionReview]) -> None:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "screener_version": SCREENER_VERSION,
        "review_count": len(reviews),
        "reviews": [r.to_dict() for r in reviews],
    }
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _competing_hypothesis_for(pattern: str, direction: str) -> str:
    if pattern == "ABC_CONT":
        if direction == "long":
            return "回调可能演变为更深的双向交易区间或双顶，若未能突破前高则沦为区间中部波动。"
        return "反弹可能演变为双向交易区间或双底，若空头无法延续则可能触发空头回补。"
    if pattern == "BOP":
        return "前期突破可能缺乏持续买/卖盘而演化为失败突破（Failed Breakout），回踩若有效跌破/涨破旧边界则原假设失效。"
    if pattern == "H3_L3":
        return "三推楔形在强趋势中常演化为失败楔形延续（Failed Wedge Continuation），单凭三次推进不可提前逆势入场。"
    if pattern == "RANGE_EDGE":
        return "区间边缘测试可能转化为真实突破（BOP 接受），需防范第二腿陷阱与强趋势 K 线直接穿透边界。"
    if pattern == "FAILED_BREAKOUT":
        return "短暂收回区间可能只是突破后的常规回踩（BOP），若次日重新收于边界外则反转失效。"
    if pattern == "MTR":
        return "主要趋势反转约有较高比例演化为宽幅交易区间或原趋势延续旗形，需二次确认且防范假反转。"
    if pattern == "FINAL_FLAG":
        return "看似最终旗形的紧缩结构仍可能在强买/卖盘推动下继续阶梯式延伸，反向突破前不可提前抢跑。"
    if pattern == "CHANNEL":
        return "通道边缘触及可能演化为顺势加速突破或反破通道线转为交易区间，逆通道轨道交易风险较高。"
    if pattern == "INSIDE_BAR_2BR":
        return "内包 K/双 K 反转在缺乏清晰父级位置时容易沦为突破模式双向扫损，需以母 K 极值作为严格失效位。"
    if pattern == "TRIANGLE":
        return "三角形突破极易出现首次假突破后反向运行，需警惕区间中部无序摆动与扩张扫损。"
    if pattern == "DOUBLE_TOP_BOTTOM":
        return "强趋势中的双顶/双底多数是顺势旗形而非反转，需结合父级趋势与颈线突破确认。"
    if pattern == "HEAD_SHOULDERS":
        return "多数头肩结构在趋势背景下实际扮演延续旗形角色，颈线未有效跌破/涨破前反转尚未确立。"
    if pattern == "VCP":
        return "波动收缩末端若缺乏量能放大与强跟随收盘，易退化为失败突破（Squat）并回落至前一级整理箱体。"
    if pattern == "OPENING_REVERSAL":
        return "日线跳空反收仅作日内开盘反转代理信号，仍需 5m/15m 结构与次日跟随确认，防范隔夜消息噪音。"
    return "当前结构缺乏足够的方向性优势，市场可能维持无序震荡。"


def run_heuristic_baseline_reviewer(packet: Mapping[str, Any]) -> list[VisionReview]:
    """Deterministic offline baseline reviewer using Stage 1 causal Brooks hints.

    Clearly tagged with ``label_source='algorithmic_heuristic_v1'`` so it is never
    confused with Multimodal AI visual inspection or human chart review.
    """
    reviews: list[VisionReview] = []
    for item in packet.get("items", []):
        snap = QuantSnapshot.from_dict(item["quant_snapshot"])
        chart_sha = str(item.get("chart_sha256", "")).lower()
        if not snap.pattern_hints:
            reviews.append(
                VisionReview(
                    symbol=snap.symbol,
                    as_of_date=snap.as_of_date,
                    label_source="algorithmic_heuristic_v1",
                    reviewer_id="pa_screener_heuristic_v1",
                    chart_sha256=chart_sha,
                    market_cycle=snap.market_cycle_hint,
                    direction="no_valid_direction",
                    primary_pattern="NONE",
                    internal_label="none",
                    order_branch="observation_only",
                    a_leg_quality="not_applicable",
                    b_leg_class="not_applicable",
                    signal_bar_offset=0,
                    confidence=0.2,
                    visual_evidence="无明确第一阶段核心 Brooks 形态粗筛锚点。",
                    competing_hypothesis="可能存在更细微的上下文结构，需多模态 AI 读图进一步确认。",
                    invalidation_condition="不适用（无候选结构）。",
                )
            )
            continue

        top = snap.pattern_hints[0]
        secondary = ", ".join(
            f"{h.pattern}({h.direction}:{h.score:.2f})" for h in snap.pattern_hints[1:3]
        )
        brooks_comp = "; ".join(
            f"{ex.get('id')}: {ex.get('contrast_note')}" for ex in top.brooks_examples
        )
        invalidation = (
            f"日线有效跌破结构止损参考区 {top.stop_anchor_price:.2f}（或出现反向强收盘吞没信号 K）"
            if top.direction == "long" and top.stop_anchor_price is not None
            else f"日线有效涨破结构止损参考区 {top.stop_anchor_price:.2f}（或出现反向强收盘吞没信号 K）"
            if top.direction == "short" and top.stop_anchor_price is not None
            else "信号 K 极值被反向强收盘破坏"
        )
        reviews.append(
            VisionReview(
                symbol=snap.symbol,
                as_of_date=snap.as_of_date,
                label_source="algorithmic_heuristic_v1",
                reviewer_id="pa_screener_heuristic_v1",
                chart_sha256=chart_sha,
                market_cycle=snap.market_cycle_hint,
                direction=top.direction,
                primary_pattern=top.pattern,
                internal_label=top.internal_label,
                secondary_context=secondary,
                order_branch="stop_confirmation",
                a_leg_quality=top.a_leg_quality,
                b_leg_class=top.b_leg_class,
                signal_bar_offset=top.signal_bar_offset,
                stop_zone_hint=top.stop_anchor_price,
                obstacle_zone_hint=None,
                confidence=round(min(0.95, max(0.1, top.score)), 3),
                visual_evidence=f"[Heuristic baseline] {top.rationale}",
                competing_hypothesis=_competing_hypothesis_for(top.pattern, top.direction),
                invalidation_condition=invalidation,
                brooks_comparison=brooks_comp,
                notes="Offline algorithmic baseline; replace with multimodal AI vision review for full visual context.",
            )
        )
    return reviews


def run_external_vision_command(
    command_template: str,
    *,
    packet_path: Path,
    output_path: Path,
    timeout_sec: int = 300,
) -> list[VisionReview]:
    """Invoke a user-supplied external vision CLI without adding network imports here.

    Supports ``{packet}`` and ``{output}`` placeholders plus env vars
    ``PA_VISION_PACKET`` and ``PA_VISION_OUTPUT``.
    """
    rendered = command_template.replace("{packet}", str(packet_path)).replace(
        "{output}", str(output_path)
    )
    args = shlex.split(rendered, posix=(os.name != "nt"))
    if os.name == "nt":
        args = [
            tok[1:-1]
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in {'"', "'"}
            else tok
            for tok in args
        ]
    env = dict(os.environ)
    env["PA_VISION_PACKET"] = str(packet_path)
    env["PA_VISION_OUTPUT"] = str(output_path)
    completed = subprocess.run(
        args,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"external vision command failed (exit {completed.returncode}): "
            f"{completed.stderr.strip() or completed.stdout.strip()}"
        )
    if not output_path.is_file():
        raise FileNotFoundError(
            f"external vision command exited 0 but did not produce {output_path}"
        )
    return load_vision_reviews(output_path)
