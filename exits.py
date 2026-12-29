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


def breakeven_price(side: str, entry: float, cost_pct: float = COST_PCT) -> float:
    """Stop that covers round-trip fees and slippage."""
    if side == "long":
        return entry * (1.0 + cost_pct)
    return entry * (1.0 - cost_pct)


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


def _bars_inside(parent: dict[str, float], lower: list[dict[str, float]], period_ms: int) -> list[dict[str, float]]:
    start = int(parent.get("ts") or 0)
    end = start + int(period_ms)
    out = []
    for bar in lower:
        ts = int(bar.get("ts") or 0)
        if start <= ts < end:
            out.append(bar)
    out.sort(key=lambda row: int(row.get("ts") or 0))
    return out


def resolve_with_lower_tf(
    side: str,
    parent: dict[str, float],
    stop: float,
    tp1: float,
    tp2: float,
    lower_bars: list[dict[str, float]] | None,
    plan: str = "A",
    parent_ms: int = 15 * 60 * 1000,
    child_ms: int = 5 * 60 * 1000,
    grandchild_bars: list[dict[str, float]] | None = None,
    grandchild_ms: int = 60 * 1000,
) -> dict[str, Any]:
    """Resolve same-bar stop+target with lower TF candles. Never invent a path."""
    resolved = resolve_bar(side, float(parent["high"]), float(parent["low"]), stop, tp1, tp2, plan=plan)
    if resolved.get("outcome") != "ambiguous":
        return resolved
    children = _bars_inside(parent, lower_bars or [], parent_ms)
    if not children:
        resolved["resolved_by"] = None
        resolved["ltf_available"] = False
        return resolved
    for child in children:
        child_res = resolve_bar(side, float(child["high"]), float(child["low"]), stop, tp1, tp2, plan=plan)
        outcome = child_res.get("outcome")
        if not outcome:
            continue
        if outcome != "ambiguous":
            child_res["resolved_by"] = "5m" if child_ms == 5 * 60 * 1000 else "ltf"
            child_res["ltf_available"] = True
            return child_res
        grands = _bars_inside(child, grandchild_bars or [], child_ms)
        if not grands:
            child_res["resolved_by"] = None
            child_res["ltf_available"] = True
            return child_res
        for grand in grands:
            g_res = resolve_bar(side, float(grand["high"]), float(grand["low"]), stop, tp1, tp2, plan=plan)
            g_out = g_res.get("outcome")
            if not g_out:
                continue
            if g_out != "ambiguous":
                g_res["resolved_by"] = "1m" if grandchild_ms == 60 * 1000 else "ltf"
                g_res["ltf_available"] = True
                return g_res
            g_res["resolved_by"] = None
            g_res["ltf_available"] = True
            return g_res
        child_res["resolved_by"] = None
        child_res["ltf_available"] = True
        return child_res
    resolved["resolved_by"] = None
    resolved["ltf_available"] = True
    return resolved


def first_outcome(
    side: str,
    entry: float,
    stop: float,
    tp1: float,
    tp2: float,
    bars: list[dict[str, float]],
    cost_pct: float = COST_PCT,
    lower_tf: list[dict[str, float]] | None = None,
    grandchild_tf: list[dict[str, float]] | None = None,
    plan: str = "A",
) -> dict[str, Any]:
    """Walk post-entry bars. Pre-entry prices must not be supplied by the caller."""
    return simulate_plan_a(
        side,
        entry,
        stop,
        tp1,
        tp2,
        bars,
        cost_pct=cost_pct,
        lower_tf=lower_tf,
        grandchild_tf=grandchild_tf,
        plan=plan,
    )


def simulate_plan_a(
    side: str,
    entry: float,
    stop: float,
    tp1: float,
    tp2: float,
    bars: list[dict[str, float]],
    cost_pct: float = COST_PCT,
    lower_tf: list[dict[str, float]] | None = None,
    grandchild_tf: list[dict[str, float]] | None = None,
    plan: str = "A",
    funding_r: float = 0.0,
) -> dict[str, Any]:
    mfe = 0.0
    mae = 0.0
    risk = abs(entry - stop) if entry and stop else 0.0
    for i, bar in enumerate(bars):
        high = float(bar["high"])
        low = float(bar["low"])
        if risk > 0:
            bar_mfe = ((high - entry) / risk) if side == "long" else ((entry - low) / risk)
            bar_mae = ((entry - low) / risk) if side == "long" else ((high - entry) / risk)
            mfe = max(mfe, bar_mfe)
            mae = max(mae, bar_mae)
        resolved = resolve_with_lower_tf(
            side,
            bar,
            stop,
            tp1,
            tp2,
            lower_tf,
            plan=plan,
            grandchild_bars=grandchild_tf,
        )
        outcome = resolved.get("outcome")
        if not outcome:
            continue
        if outcome == "ambiguous":
            return {
                "outcome": "ambiguous",
                "r": None,
                "r_conservative": r_after_cost(side, entry, stop, stop, cost_pct) - funding_r,
                "r_optimistic": r_after_cost(side, entry, stop, tp1, cost_pct) - funding_r,
                "bars": i + 1,
                "exclude_from_win_loss": True,
                "ambiguous": True,
                "mfe_r": round(mfe, 4),
                "mae_r": round(mae, 4),
                "resolved_by": resolved.get("resolved_by"),
                "ltf_available": bool(resolved.get("ltf_available")),
            }
        if outcome == "stop":
            exit_px = stop
        elif plan == "A":
            exit_px = tp1
            outcome = "tp1" if outcome in {"tp1", "tp_main", "tp1_and_tp2"} else outcome
        elif outcome in {"tp_main", "tp1_and_tp2"}:
            exit_px = tp2
            outcome = "tp_main"
        else:
            exit_px = tp1
        return {
            "outcome": outcome,
            "r": r_after_cost(side, entry, stop, exit_px, cost_pct) - funding_r,
            "bars": i + 1,
            "exclude_from_win_loss": False,
            "ambiguous": False,
            "mfe_r": round(mfe, 4),
            "mae_r": round(mae, 4),
            "exit_px": exit_px,
            "resolved_by": resolved.get("resolved_by"),
        }
    if not bars:
        return {"outcome": "invalid", "r": 0.0, "bars": 0, "exclude_from_win_loss": True, "ambiguous": False}
    last = float(bars[-1]["close"])
    return {
        "outcome": "timeout",
        "r": r_after_cost(side, entry, stop, last, cost_pct) - funding_r,
        "bars": len(bars),
        "exclude_from_win_loss": False,
        "ambiguous": False,
        "mfe_r": round(mfe, 4),
        "mae_r": round(mae, 4),
        "exit_px": last,
    }


def _hit_stop(side: str, high: float, low: float, stop: float) -> bool:
    return low <= stop if side == "long" else high >= stop


def _hit_tp(side: str, high: float, low: float, tp: float) -> bool:
    return high >= tp if side == "long" else low <= tp


def simulate_partial_plan(
    plan: str,
    side: str,
    entry: float,
    stop: float,
    tp1: float,
    tp2: float,
    bars: list[dict[str, float]],
    cost_pct: float = COST_PCT,
    atr: float | None = None,
    trail_atr: float = 1.5,
    split_ok: bool = True,
    funding_r: float = 0.0,
    time_stop_bars: int | None = None,
) -> dict[str, Any]:
    """Plans B/C/D on an identical entry path. Plan A remains full TP1 exit."""
    if plan == "A" or not split_ok:
        result = simulate_plan_a(side, entry, stop, tp1, tp2, bars, cost_pct=cost_pct, funding_r=funding_r)
        if not split_ok and plan != "A":
            result["split_executable"] = False
            result["fallback_plan"] = "A"
        else:
            result["split_executable"] = True
        result["plan"] = "A" if (plan != "A" and not split_ok) else plan
        return result

    remaining_stop = stop
    took_tp1 = False
    realized = 0.0
    first_frac = 0.5
    rest_frac = 0.5
    mfe = 0.0
    mae = 0.0
    risk = abs(entry - stop) if entry and stop else 0.0
    be = breakeven_price(side, entry, cost_pct)
    trail = None
    events: list[str] = []
    limit = len(bars) if time_stop_bars is None else min(len(bars), int(time_stop_bars))

    def _r(exit_px: float, frac: float, extra_cost: float = 0.0) -> float:
        return frac * (r_after_cost(side, entry, stop, exit_px, cost_pct) - extra_cost)

    for i, bar in enumerate(bars[:limit]):
        high = float(bar["high"])
        low = float(bar["low"])
        if risk > 0:
            bar_mfe = ((high - entry) / risk) if side == "long" else ((entry - low) / risk)
            bar_mae = ((entry - low) / risk) if side == "long" else ((high - entry) / risk)
            mfe = max(mfe, bar_mfe)
            mae = max(mae, bar_mae)
        hit_sl = _hit_stop(side, high, low, remaining_stop)
        hit_tp1 = _hit_tp(side, high, low, tp1)
        hit_tp2 = _hit_tp(side, high, low, tp2)
        if not took_tp1:
            if hit_sl and (hit_tp1 or hit_tp2):
                return {
                    "plan": plan,
                    "outcome": "ambiguous",
                    "r": None,
                    "r_conservative": r_after_cost(side, entry, stop, stop, cost_pct) - funding_r,
                    "r_optimistic": r_after_cost(side, entry, stop, tp1, cost_pct) - funding_r,
                    "bars": i + 1,
                    "exclude_from_win_loss": True,
                    "ambiguous": True,
                    "split_executable": True,
                    "mfe_r": round(mfe, 4),
                    "mae_r": round(mae, 4),
                    "events": events,
                }
            if hit_sl:
                return {
                    "plan": plan,
                    "outcome": "stop",
                    "r": r_after_cost(side, entry, stop, stop, cost_pct) - funding_r,
                    "bars": i + 1,
                    "exclude_from_win_loss": False,
                    "ambiguous": False,
                    "split_executable": True,
                    "mfe_r": round(mfe, 4),
                    "mae_r": round(mae, 4),
                    "events": events + ["stop_before_tp1"],
                }
            if hit_tp1:
                took_tp1 = True
                realized += _r(tp1, first_frac)
                events.append("tp1_partial")
                if plan == "C":
                    remaining_stop = be
                    events.append("move_be")
                elif plan == "D":
                    trail_dist = float(atr or abs(entry - stop)) * float(trail_atr)
                    trail = (high - trail_dist) if side == "long" else (low + trail_dist)
                    remaining_stop = trail
                    events.append(f"atr_trail_{trail_atr}")
                if hit_tp2:
                    realized += _r(tp2, rest_frac)
                    events.append("tp2_same_bar")
                    return {
                        "plan": plan,
                        "outcome": "tp1_and_tp2",
                        "r": realized - funding_r,
                        "bars": i + 1,
                        "exclude_from_win_loss": False,
                        "ambiguous": False,
                        "split_executable": True,
                        "mfe_r": round(mfe, 4),
                        "mae_r": round(mae, 4),
                        "events": events,
                    }
                continue
        else:
            if plan == "D" and atr:
                trail_dist = float(atr) * float(trail_atr)
                if side == "long":
                    trail = max(float(trail or remaining_stop), high - trail_dist)
                else:
                    trail = min(float(trail or remaining_stop), low + trail_dist)
                remaining_stop = trail
            hit_sl = _hit_stop(side, high, low, remaining_stop)
            hit_tp2 = _hit_tp(side, high, low, tp2)
            if hit_sl and hit_tp2:
                return {
                    "plan": plan,
                    "outcome": "ambiguous",
                    "r": None,
                    "r_conservative": realized + _r(remaining_stop, rest_frac) - funding_r,
                    "r_optimistic": realized + _r(tp2, rest_frac) - funding_r,
                    "bars": i + 1,
                    "exclude_from_win_loss": True,
                    "ambiguous": True,
                    "split_executable": True,
                    "mfe_r": round(mfe, 4),
                    "mae_r": round(mae, 4),
                    "events": events,
                }
            if hit_tp2:
                realized += _r(tp2, rest_frac)
                events.append("tp2")
                return {
                    "plan": plan,
                    "outcome": "tp_main",
                    "r": realized - funding_r,
                    "bars": i + 1,
                    "exclude_from_win_loss": False,
                    "ambiguous": False,
                    "split_executable": True,
                    "mfe_r": round(mfe, 4),
                    "mae_r": round(mae, 4),
                    "events": events,
                }
            if hit_sl:
                realized += _r(remaining_stop, rest_frac)
                tag = "be_stop" if plan == "C" else ("trail_stop" if plan == "D" else "original_sl_after_tp1")
                events.append(tag)
                return {
                    "plan": plan,
                    "outcome": tag,
                    "r": realized - funding_r,
                    "bars": i + 1,
                    "exclude_from_win_loss": False,
                    "ambiguous": False,
                    "split_executable": True,
                    "mfe_r": round(mfe, 4),
                    "mae_r": round(mae, 4),
                    "events": events,
                }
            if plan == "B" and _hit_stop(side, high, low, entry):
                events.append("back_to_entry_after_tp1")

    last = float(bars[limit - 1]["close"]) if limit else entry
    if took_tp1:
        realized += _r(last, rest_frac)
        outcome = "time_stop_after_tp1"
    else:
        realized = r_after_cost(side, entry, stop, last, cost_pct)
        outcome = "timeout"
    return {
        "plan": plan,
        "outcome": outcome,
        "r": realized - funding_r,
        "bars": limit,
        "exclude_from_win_loss": False,
        "ambiguous": False,
        "split_executable": True,
        "mfe_r": round(mfe, 4),
        "mae_r": round(mae, 4),
        "events": events,
        "exit_px": last,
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


def contracts_for_risk(
    equity: float,
    risk_frac: float,
    entry: float,
    stop: float,
    ct_val: float,
    lot_sz: float,
    min_sz: float,
) -> dict[str, Any]:
    """Skip when the exchange minimum size would exceed the configured risk."""
    risk_cash = equity * risk_frac
    per_contract = abs(entry - stop) * ct_val
    if per_contract <= 0 or lot_sz <= 0 or min_sz <= 0:
        return {"ok": False, "reason": "missing_contract_meta", "contracts": 0.0}
    raw = risk_cash / per_contract
    steps = int(raw / lot_sz)
    contracts = steps * lot_sz
    min_risk = min_sz * per_contract
    if min_risk > risk_cash + 1e-12:
        return {
            "ok": False,
            "reason": "min_size_exceeds_risk",
            "contracts": 0.0,
            "min_risk": min_risk,
            "risk_cash": risk_cash,
        }
    if contracts < min_sz:
        contracts = min_sz
    return {"ok": True, "contracts": contracts, "risk_cash": risk_cash, "min_risk": min_risk}
