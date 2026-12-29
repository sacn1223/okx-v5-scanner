"""Point-in-time candle availability. OKX ts is the candle open time."""

from __future__ import annotations

from typing import Any

import numpy as np

BAR_MS = {
    "1m": 60 * 1000,
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "1H": 60 * 60 * 1000,
    "4H": 4 * 60 * 60 * 1000,
}


def candle_closed(ts_ms: float, bar: str, decision_ms: float, confirm: float | None = 1.0) -> bool:
    """A candle is usable only after it is confirmed and its close time has arrived."""
    if confirm is not None and float(confirm) < 1.0:
        return False
    period = BAR_MS[bar]
    return float(ts_ms) + period <= float(decision_ms)


def last_closed_index(candles: dict[str, np.ndarray], bar: str, decision_ms: float) -> int:
    ts = candles.get("ts")
    if ts is None or getattr(ts, "size", 0) == 0:
        return -1
    confirm = candles.get("confirm")
    period = BAR_MS[bar]
    cutoff = float(decision_ms) - period
    idx = int(np.searchsorted(ts, cutoff, side="right") - 1)
    while idx >= 0:
        conf = None if confirm is None or confirm.size <= idx else float(confirm[idx])
        if candle_closed(float(ts[idx]), bar, decision_ms, conf):
            return idx
        idx -= 1
    return -1


def slice_closed(candles: dict[str, np.ndarray], bar: str, decision_ms: float) -> dict[str, np.ndarray]:
    idx = last_closed_index(candles, bar, decision_ms)
    if idx < 0:
        empty = np.array([], dtype=float)
        return {k: empty for k in candles}
    return {k: v[: idx + 1] for k, v in candles.items()}


def next_bar_open_index(candles: dict[str, np.ndarray], decision_ms: float) -> int:
    """First bar whose open is at or after the decision time."""
    ts = candles.get("ts")
    if ts is None or getattr(ts, "size", 0) == 0:
        return -1
    idx = int(np.searchsorted(ts, float(decision_ms), side="left"))
    if idx >= int(ts.size):
        return -1
    return idx


def describe_closed_set(decision_ms: float) -> dict[str, Any]:
    """Human-readable closed windows for a decision timestamp."""
    out: dict[str, Any] = {"decision_ms": decision_ms}
    for bar, period in BAR_MS.items():
        close_ms = (int(decision_ms) // period) * period
        open_ms = close_ms - period
        if close_ms > decision_ms:
            close_ms -= period
            open_ms -= period
        out[bar] = {"open_ms": open_ms, "close_ms": close_ms}
    return out
