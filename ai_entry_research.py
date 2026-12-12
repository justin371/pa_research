"""AI-labelled Daily entry hypotheses; isolated from the human-contract engine.

This small research adapter supports one explicitly limited experiment: a stop
entry beyond the last completed signal bar, a stop beyond a selected pivot,
and an exit at a previously visible obstacle. It never authorizes a trade or
certifies that an AI's chosen structure, chart cutoff, or blind state is true.
"""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import sys

from pa_source_binding import require_source_snapshot, verify_source_snapshot


class ResearchInputError(ValueError):
    pass


def _number(value, name, zero=False):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ResearchInputError(f"{name}: finite numeric value required") from None
    if not result.is_finite() or result < 0 or (not zero and result == 0):
        raise ResearchInputError(f"{name}: {'nonnegative' if zero else 'positive'} finite value required")
    return result


def _date(value):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ResearchInputError("ISO session date required") from None
    if parsed.isoformat() != value:
        raise ResearchInputError("canonical ISO session date required")
    return value


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def canonical_bars(rows, symbol):
    """Normalize only supplied bars; reject duplicate, unsorted or invalid data."""
    bars = []
    for row in rows:
        if row.get("Symbol") != symbol:
            raise ResearchInputError("bar symbol mismatch")
        day = _date(row.get("Date"))
        if bars and day <= bars[-1]["Date"]:
            raise ResearchInputError("bars must have unique increasing dates")
        values = {key: _number(row.get(key), key) for key in ("Open", "High", "Low", "Close")}
        if not values["Low"] <= min(values["Open"], values["Close"]) <= max(values["Open"], values["Close"]) <= values["High"]:
            raise ResearchInputError("invalid OHLC geometry")
        values["Volume"] = _number(row.get("Volume"), "Volume", zero=True)
        bars.append({"Symbol": symbol, "Date": day,
                     **{key: str(value.normalize()) for key, value in values.items()}})
    return bars


def assess_geometry(proposal, prefix):
    """Compute first-obstacle net R from pre-cutoff anchors, never from future bars."""
    for field in ("id", "symbol", "reviewer_model", "pattern_hypothesis", "premise",
                  "invalidation", "cost_assumption"):
        if not isinstance(proposal.get(field), str) or not proposal[field].strip():
            raise ResearchInputError(f"{field}: nonempty text required")
    for field, expected in (("label_source", "ai_chart_review"), ("timeframe", "Daily"),
                            ("session_state", "historical_close"),
                            ("order_branch", "stop_confirmation"), ("gap_policy", "skip")):
        if proposal.get(field) != expected:
            raise ResearchInputError(f"{field} must be {expected} in this adapter")
    if proposal.get("direction") not in ("long", "short"):
        raise ResearchInputError("direction must be long or short")
    if proposal.get("visual_admission") not in ("candidate", "rejected"):
        raise ResearchInputError("visual_admission must be candidate or rejected")
    for field in ("entry_valid_bars", "max_hold_bars"):
        if type(proposal.get(field)) is not int or proposal[field] <= 0:
            raise ResearchInputError(f"{field}: positive integer required")
    cutoff = _date(proposal.get("decision_date"))
    bars = canonical_bars(prefix, proposal["symbol"])
    if not bars or bars[-1]["Date"] != cutoff:
        raise ResearchInputError("prefix must end exactly at the completed decision session")
    by_date = {bar["Date"]: bar for bar in bars}
    try:
        pivot = by_date[_date(proposal.get("stop_anchor_date"))]
        obstacle = by_date[_date(proposal.get("obstacle_anchor_date"))]
    except KeyError:
        raise ResearchInputError("anchors must exist in the visible prefix") from None
    if obstacle["Date"] >= cutoff:
        raise ResearchInputError("obstacle must predate the signal bar")
    tick = _number(proposal.get("tick_size"), "tick_size")
    slip = _number(proposal.get("slippage_per_fill"), "slippage_per_fill", zero=True)
    fee = _number(proposal.get("fee_per_share_per_fill"), "fee_per_share_per_fill", zero=True)
    minimum = _number(proposal.get("minimum_net_R"), "minimum_net_R")

    def price(bar, field):
        return (Decimal(bar[field]) / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick

    long = proposal["direction"] == "long"
    sign = Decimal(1 if long else -1)
    entry = price(bars[-1], "High" if long else "Low") + sign * tick
    stop = price(pivot, "Low" if long else "High") - sign * tick
    target = price(obstacle, "High" if long else "Low")
    if min(entry, stop, target) <= 0 or sign * (entry - stop) <= 0 or sign * (target - entry) <= 0:
        raise ResearchInputError("stop, entry and first obstacle must be ordered in the proposed direction")
    entry_fill = entry + sign * slip
    stop_fill = stop - sign * slip
    target_fill = target - sign * slip
    if min(entry_fill, stop_fill, target_fill) <= 0:
        raise ResearchInputError("cost assumptions produce a nonpositive fill price")
    risk = sign * (entry_fill - stop_fill) + 2 * fee
    reward = sign * (target_fill - entry_fill) - 2 * fee
    ratio = reward / risk
    return {
        "entry_trigger": str(entry), "structural_stop": str(stop),
        "first_obstacle": str(target), "entry_fill_assumption": str(entry_fill),
        "net_risk_per_share": str(risk), "net_reward_per_share": str(reward),
        "net_R": str(ratio), "minimum_net_R": str(minimum),
        "geometry_meets_threshold": ratio >= minimum,
        "visual_admission": proposal["visual_admission"],
        "price_normalization": "nearest declared tick, ROUND_HALF_UP",
        "label_source": "ai_chart_review", "trade_authorized": False,
        "win_rate_status": "not_computable", "blind_state": "not_independently_verified",
    }


def freeze_hypothesis(proposal, prefix, chart_bytes):
    """Local content binding only: not an independent or backdate-proof attestation."""
    source = _bound_source()
    if not isinstance(chart_bytes, bytes) or not chart_bytes:
        raise ResearchInputError("nonempty inspected chart bytes required")
    bars = canonical_bars(prefix, proposal.get("symbol"))
    # JSON round-trip detaches mutable caller-owned dictionaries.
    proposal = json.loads(json.dumps(proposal, allow_nan=False))
    record = {
        "format": "ai-entry-research-v1", "proposal": proposal, "prefix": bars,
        "chart_sha256": hashlib.sha256(chart_bytes).hexdigest(),
        "assessment": assess_geometry(proposal, bars),
        "frozen_at_utc": datetime.now(timezone.utc).isoformat(),
        "attestation": "local_content_only",
        "adapter_source_sha256": source.sha256,
    }
    verify_source_snapshot(source, "AI entry research adapter")
    return {"record": record, "sha256": _digest(record)}


def _bound_source():
    source = require_source_snapshot(sys.modules.get(__name__), globals(), Path(__file__),
                                     "AI entry research adapter")
    verify_source_snapshot(source, "AI entry research adapter")
    return source


def replay_hypothesis(frozen, chart_bytes, future):
    """Require the same source-bound implementation that froze the hypothesis."""
    source = _bound_source()
    if frozen["record"].get("adapter_source_sha256") != source.sha256:
        raise ResearchInputError("adapter version differs from the frozen hypothesis")
    result = _replay_path(frozen, chart_bytes, future)
    verify_source_snapshot(source, "AI entry research adapter")
    return result


def _replay_path(frozen, chart_bytes, future):
    """Paper OHLC path; ambiguous ordering has no point estimate of realized R.

    Entry expires after the declared number of future sessions. An opening gap
    past the entry is skipped. Before entry, structural invalidation cancels it.
    Intrabar stop/entry ordering and stop/obstacle ordering are never invented.
    No discretionary thesis updates or automatic retries are simulated.
    """
    record = frozen["record"]
    if frozen.get("sha256") != _digest(record):
        raise ResearchInputError("frozen content changed")
    if record.get("format") != "ai-entry-research-v1" or record.get("attestation") != "local_content_only":
        raise ResearchInputError("unsupported receipt")
    if hashlib.sha256(chart_bytes).hexdigest() != record["chart_sha256"]:
        raise ResearchInputError("chart content changed")
    p = record["proposal"]
    geometry = assess_geometry(p, record["prefix"])
    if record["assessment"] != geometry:
        raise ResearchInputError("frozen assessment changed")
    bars = canonical_bars(future, p["symbol"])
    if bars and bars[0]["Date"] <= p["decision_date"]:
        raise ResearchInputError("replay bars must be strictly after the decision")
    base = {"proposal_id": p["id"], "label_source": "ai_chart_review",
            "trade_authorized": False, "win_rate_status": "not_computable",
            "blind_state": "not_independently_verified", "realized_R": None,
            "entry_date": None, "entry_price": None, "exit_date": None, "exit_price": None}
    if p["visual_admission"] == "rejected":
        return dict(base, status="visual_rejected")
    if not geometry["geometry_meets_threshold"]:
        return dict(base, status="geometry_rejected")
    long = p["direction"] == "long"
    sign = Decimal(1 if long else -1)
    entry, stop, target = (Decimal(geometry[key]) for key in ("entry_trigger", "structural_stop", "first_obstacle"))
    entry_fill = Decimal(geometry["entry_fill_assumption"])
    slip = Decimal(str(p["slippage_per_fill"]))
    fee = Decimal(str(p["fee_per_share_per_fill"]))
    risk = Decimal(geometry["net_risk_per_share"])
    entered_at = None

    def finish(status, day, raw_exit):
        fill = raw_exit - sign * slip
        result = dict(base, status=status, exit_date=day, exit_price=str(fill))
        result["realized_R"] = str((sign * (fill - entry_fill) - 2 * fee) / risk)
        return result

    for index, bar in enumerate(bars):
        day = bar["Date"]
        op, high, low, close = (Decimal(bar[key]) for key in ("Open", "High", "Low", "Close"))
        stop_open = op <= stop if long else op >= stop
        target_open = op >= target if long else op <= target
        stop_hit = low <= stop if long else high >= stop
        target_hit = high >= target if long else low <= target
        if entered_at is None:
            if index >= p["entry_valid_bars"]:
                return dict(base, status="entry_expired")
            if stop_open:
                return dict(base, status="cancelled_before_entry", decision_date=day)
            if (op > entry if long else op < entry):
                return dict(base, status="entry_gap_skipped", decision_date=day)
            trigger_hit = high >= entry if long else low <= entry
            # An open exactly at the trigger orders entry before later extremes.
            if trigger_hit and stop_hit and op != entry:
                return dict(base, status="ambiguous_entry_stop_order", decision_date=day)
            if not trigger_hit:
                if stop_hit:
                    return dict(base, status="cancelled_before_entry", decision_date=day)
                continue
            entered_at = index
            base.update(entry_date=day, entry_price=str(entry_fill))
        else:
            if stop_open:
                return finish("stop_gap", day, op)
            if target_open:
                # Limit-profit gap improvement is not assumed.
                return finish("first_obstacle", day, target)
        if stop_hit and target_hit:
            return dict(base, status="ambiguous_stop_obstacle_order", decision_date=day)
        if stop_hit:
            return finish("structural_stop", day, stop)
        if target_hit:
            return finish("first_obstacle", day, target)
        if index - entered_at + 1 >= p["max_hold_bars"]:
            return finish("time_exit", day, close)
    if entered_at is not None:
        return dict(base, status="open_at_data_end")
    return dict(base, status="entry_expired" if len(bars) >= p["entry_valid_bars"] else "awaiting_data")
