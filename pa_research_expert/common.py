"""Shared schema validation primitives for external-human PA H/L calibration."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import math
from pathlib import Path
from typing import Any

from pa_research_backtest._fs import sha256_bytes, sha256_file


CANONICAL_MANIFEST_SHA256 = "d1616e568bceebbe605d498548ffc5c346cec1365831ba9035ab131ad9765b23"
TRADE_STATISTICS_BOUNDARY: dict[str, Any] = {
    "completed_trade_denominator": 0,
    "validated_win_rate": "not-computable",
    "conclusion": "no-new-positive",
}


@dataclass
class Validation:
    """Structured error and eligibility collector for read-only validators."""

    errors: list[str] = field(default_factory=list)
    ineligible_reasons: list[str] = field(default_factory=list)

    def error(self, message: str) -> None:
        self.errors.append(message)

    def ineligible(self, message: str) -> None:
        self.ineligible_reasons.append(message)


def load_json_bytes(payload: bytes, source: object) -> Any:
    """Decode UTF-8 JSON bytes or raise ValueError with source context."""

    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read valid UTF-8 JSON: {source}: {exc}") from exc


def load_json(path: Path) -> Any:
    """Read and decode a UTF-8 JSON file or raise ValueError."""

    try:
        return load_json_bytes(path.read_bytes(), path)
    except OSError as exc:
        raise ValueError(f"cannot read valid UTF-8 JSON: {path}: {exc}") from exc


def exact_fields(value: Any, expected: set[str], location: str, result: Validation) -> bool:
    """Verify that a JSON object has the exact expected key set."""

    if not isinstance(value, dict):
        result.error(f"{location} must be an object")
        return False
    missing = sorted(expected - set(value))
    extra = sorted(set(value) - expected)
    if missing:
        result.error(f"{location} missing fields: {', '.join(missing)}")
    if extra:
        result.error(f"{location} unknown fields: {', '.join(extra)}")
    return not missing and not extra


def is_allowed_string(value: Any, allowed: set[str]) -> bool:
    """Return whether a JSON value is a string inside the closed enum."""

    return isinstance(value, str) and value in allowed


def is_json_integer(value: Any) -> bool:
    """Return whether a finite JSON number has an integral mathematical value."""

    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value) and value.is_integer()


def parse_time(value: Any, location: str, result: Validation) -> datetime | None:
    """Parse an ISO-8601 timestamp requiring an explicit timezone offset."""

    if not isinstance(value, str) or not value.strip():
        result.error(f"{location} must be a non-empty ISO-8601 timestamp")
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        result.error(f"{location} is not a valid ISO-8601 timestamp")
        return None
    if parsed.tzinfo is None:
        result.error(f"{location} must include a timezone offset")
        return None
    return parsed


def trade_statistics_boundary() -> dict[str, Any]:
    """Return a fresh copy of the research-only trade statistics boundary block."""

    return dict(TRADE_STATISTICS_BOUNDARY)


__all__ = [
    "CANONICAL_MANIFEST_SHA256",
    "TRADE_STATISTICS_BOUNDARY",
    "Validation",
    "exact_fields",
    "is_allowed_string",
    "is_json_integer",
    "load_json",
    "load_json_bytes",
    "parse_time",
    "sha256_bytes",
    "sha256_file",
    "trade_statistics_boundary",
]
