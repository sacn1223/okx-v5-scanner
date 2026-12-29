"""Exit-path resolution and R accounting. Same-bar TP1+TP2 is not a loss."""

from __future__ import annotations

from typing import Any

COST_PCT = 0.0009  # maker+taker+slippage default total 0.09%


def r_after_cost(side: str, entry: float, stop: float, exit_px: float, cost_pct: float = COST_PCT) -> float:
    risk = abs(entry - stop)
    if risk <= 0 or entry <= 0:
        return 0.0
    raw = (exit_px - entry) if side == "long" else (entry - exit_px)
    cost = entry * cost_pct
    return (raw - cost) / risk


def resolve_bar(
    side: str,
    high: float,
    low: float,
    stop: float,
    tp1: float,
    tp2: float,
    plan: str = "A",
) -> dict[str, Any]:
    hit_stop = low <= stop if side == "long" else high >= stop
    hit_tp1 = high >= tp1 if side == "long" else low <= tp1
    hit_tp2 = high >= tp2 if side == "long" else low <= tp2
    if hit_stop and (hit_tp1 or hit_tp2):
        return {"outcome": "ambiguous", "conservative": "stop", "optimistic": "tp2" if hit_tp2 else "tp1"}
    if hit_stop:
        return {"outcome": "stop"}
    if hit_tp1 and hit_tp2:
        # Plan A exits all at TP1 even if TP2 was also touched on the same bar.
        if plan == "A":
            return {"outcome": "tp1", "also_touched_tp2": True}
        return {"outcome": "tp1_and_tp2", "also_touched_tp2": True}
    if hit_tp2:
        return {"outcome": "tp_main"}
    if hit_tp1:
        return {"outcome": "tp1"}
    return {"outcome": None}


def simulate_plan_a(
    side: str,
    entry: float,
    stop: float,
    tp1: float,
    tp2: float,
    bars: list[dict[str, float]],
    cost_pct: float = COST_PCT,
) -> dict[str, Any]:
    for i, bar in enumerate(bars):
        resolved = resolve_bar(side, float(bar["high"]), float(bar["low"]), stop, tp1, tp2, plan="A")
        outcome = resolved.get("outcome")
        if not outcome:
            continue
        if outcome == "ambiguous":
            return {
                "outcome": "ambiguous",
                "r_conservative": r_after_cost(side, entry, stop, stop, cost_pct),
                "r_optimistic": r_after_cost(side, entry, stop, tp1, cost_pct),
                "bars": i + 1,
                "exclude_from_win_loss": True,
            }
        exit_px = stop if outcome == "stop" else tp1
        return {
            "outcome": outcome,
            "r": r_after_cost(side, entry, stop, exit_px, cost_pct),
            "bars": i + 1,
            "exclude_from_win_loss": False,
        }
    if not bars:
        return {"outcome": "invalid", "r": 0.0, "bars": 0, "exclude_from_win_loss": True}
    last = float(bars[-1]["close"])
    return {
        "outcome": "timeout",
        "r": r_after_cost(side, entry, stop, last, cost_pct),
        "bars": len(bars),
        "exclude_from_win_loss": False,
    }


def lot_feasible(contracts: float, lot_sz: float, min_sz: float, split_frac: float = 0.5) -> dict[str, Any]:
    if lot_sz <= 0 or min_sz <= 0 or contracts <= 0:
        return {"feasible": False, "reason": "missing_contract_meta"}
    first = contracts * split_frac
    rest = contracts - first
    def _ok(sz: float) -> bool:
        steps = round(sz / lot_sz)
        return sz + 1e-12 >= min_sz and abs(steps * lot_sz - sz) <= 1e-8
    if not _ok(contracts):
        return {"feasible": False, "reason": "below_min_or_step"}
    if not (_ok(first) and _ok(rest)):
        return {"feasible": False, "reason": "cannot_split_lot", "first": first, "rest": rest}
    return {"feasible": True, "first": first, "rest": rest}
