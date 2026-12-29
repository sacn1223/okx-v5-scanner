#!/usr/bin/env python3
"""Pre-registered V5-F research runner. Does not change formal V5-D."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable

import numpy as np

import backtest as bt
import scanner as sc
import v5d
import v5e
from closed_bars import BAR_MS, last_closed_index, next_bar_open_index
from exits import contracts_for_risk, simulate_partial_plan, simulate_plan_a
from scanner_config import load_config

FOLDS = [
    {"name": "WF1", "start_ms": 1775001600000, "end_ms": 1782864000000, "role": "train"},
    {"name": "WF2", "start_ms": 1782864000000, "end_ms": 1790812800000, "role": "validate"},
    {"name": "WF3", "start_ms": 1790812800000, "end_ms": 1794873600000, "role": "validate"},  # 2026-11-17
    {"name": "OLD_HOLDOUT", "start_ms": 1796083200000, "end_ms": 1798675199000, "role": "final_check_only"},
]
LIQUID = {"BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"}
COST = bt.COST


def _hour(ts_ms: float) -> int:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).hour


def _btc_aligned(side: str, h4b: dict[str, Any], h1b: dict[str, Any]) -> bool:
    if side == "long":
        return h4b.get("trend") == "bull" and h1b.get("trend") == "bull"
    return h4b.get("trend") == "bear" and h1b.get("trend") == "bear"


def collect_fold(fold: dict[str, Any], market: dict[str, Any], cfg: dict[str, Any], decision_bar: str = "15m") -> list[dict[str, Any]]:
    start_ms = int(fold["start_ms"])
    end_ms = int(fold["end_ms"])
    books = market["books"]
    pre = market["pre"]
    stamp_src = market["btc_m15"]["ts"] if decision_bar == "15m" else market["btc_1h"]["ts"]
    stamps = [float(ts) for ts in stamp_src if start_ms <= float(ts) < end_ms]
    cache: dict[tuple[str, str, int], dict[str, Any]] = {}

    def analyze(inst: str, bar: str, idx: int, vwap: int) -> dict[str, Any]:
        key = (inst, bar, idx)
        if key not in cache:
            cache[key] = bt.analyze_precomputed(pre[inst][bar], idx, vwap)
        return cache[key]

    events: list[dict[str, Any]] = []
    btc4: dict[int, dict[str, Any]] = {}
    btc1: dict[int, dict[str, Any]] = {}
    for ts in stamps:
        decision_ms = ts + BAR_MS[decision_bar]
        i4b = last_closed_index(market["btc_4h"], "4H", decision_ms)
        i1b = last_closed_index(market["btc_1h"], "1H", decision_ms)
        if i4b < 0 or i1b < 0:
            continue
        if i4b not in btc4:
            btc4[i4b] = bt.analyze_precomputed(market["btc_pre_4h"], i4b, 6)
        if i1b not in btc1:
            btc1[i1b] = bt.analyze_precomputed(market["btc_pre_1h"], i1b, 24)
        h4b, h1b = btc4[i4b], btc1[i1b]
        regime = sc.detect_regime(h4b, h1b)
        breadth_vals = []
        frames = {}
        for inst in bt.SYMBOLS:
            i_dec = last_closed_index(books[inst][decision_bar], decision_bar, decision_ms)
            i1h = last_closed_index(books[inst]["1H"], "1H", decision_ms)
            i4h = last_closed_index(books[inst]["4H"], "4H", decision_ms)
            if i_dec < 60 or i1h < 0 or i4h < 0:
                continue
            h4 = analyze(inst, "4H", i4h, 6)
            h1 = analyze(inst, "1H", i1h, 24)
            entry_tf = analyze(inst, decision_bar, i_dec, 96 if decision_bar == "15m" else 24)
            if h4.get("ok") and h1.get("ok") and entry_tf.get("ok"):
                frames[inst] = (h4, h1, entry_tf)
                breadth_vals.append(1.0 if h1.get("trend") == "bull" else (0.0 if h1.get("trend") == "bear" else 0.5))
        breadth = None if not breadth_vals else float(sum(breadth_vals) / len(breadth_vals))
        v5e_regime = v5e.classify_regime(h4b, h1b, breadth=breadth, atr_percentile=h1b.get("atr_percentile"))
        for inst, (h4, h1, entry_tf) in frames.items():
            last = float(entry_tf["close"])
            ev = bt.evaluate_v5d_fixed({"instId": inst, "last": last}, regime, cfg, h4, h1, entry_tf)
            if not ev.get("ready") or not ev.get("setup"):
                continue
            setup = ev["setup"]
            path, lower, fill_px, fill_ts, fill_state = bt.path_after_fill(books[inst]["5m"], books[inst].get("1m"), decision_ms)
            if fill_state != "simulated" or fill_px is None or not path:
                continue
            atr1h = float(h1.get("atr") or 0.0)
            atr15 = float(entry_tf.get("atr") or 0.0)
            stop = float(setup["stop"])
            events.append(
                {
                    "fold": fold["name"],
                    "decision_ms": decision_ms,
                    "instId": inst,
                    "setup": setup,
                    "h4": h4,
                    "h1": h1,
                    "entry_tf": entry_tf,
                    "regime": v5e_regime,
                    "btc_aligned": _btc_aligned(str(setup.get("side")), h4b, h1b),
                    "hour": _hour(decision_ms),
                    "atr1h": atr1h,
                    "atr_entry": atr15,
                    "fill_px": fill_px,
                    "fill_ts": fill_ts,
                    "path": path,
                    "lower": lower,
                    "stop_atr": abs(fill_px - stop) / atr1h if atr1h else None,
                    "chase": float(setup.get("anti_chase_distance") or 0.0),
                    "rr_near": float(setup.get("rr_near") or 0.0),
                    "m5": books[inst]["5m"],
                }
            )
    return events


def _book_trade(event: dict[str, Any], fill_px: float, stop: float, tp1: float, tp2: float, path: list[dict[str, float]], plan: str = "A") -> dict[str, Any]:
    setup = event["setup"]
    side = str(setup["side"])
    if (side == "long" and fill_px <= stop) or (side == "short" and fill_px >= stop):
        r = ((fill_px - float(setup["entry"])) if side == "long" else (float(setup["entry"]) - fill_px)) / max(abs(float(setup["entry"]) - stop), 1e-9)
        trade = {"outcome": "gap_stop", "r": min(r, -1.0), "bars": 1, "ambiguous": False, "exclude_from_win_loss": False}
    elif plan == "A":
        trade = simulate_plan_a(side, fill_px, stop, tp1, tp2, path, cost_pct=COST, lower_tf=event.get("lower"))
    else:
        trade = simulate_partial_plan(plan, side, fill_px, stop, tp1, tp2, path, cost_pct=COST, atr=event.get("atr1h"), split_ok=True)
    trade.update(
        {
            "instId": event["instId"],
            "side": side,
            "mode": setup.get("mode"),
            "regime": event["regime"],
            "hour": event["hour"],
            "btc_aligned": event["btc_aligned"],
            "rr_near": event["rr_near"],
            "stop_atr": event["stop_atr"],
            "chase": event["chase"],
            "fill_px": fill_px,
            "decision_ms": event["decision_ms"],
            "fold": event["fold"],
        }
    )
    return trade


def replay(
    events: list[dict[str, Any]],
    accept: Callable[[dict[str, Any]], bool],
    transform: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    cooldown: dict[str, float] = {}
    open_until: list[float] = []
    seen: set[str] = set()
    for event in events:
        if not accept(event):
            continue
        inst = event["instId"]
        setup = event["setup"]
        event_id = str(setup.get("event_id") or f"{inst}|{setup.get('side')}|{setup.get('mode')}|{setup.get('confirm_level')}")
        if event_id in seen:
            continue
        if cooldown.get(inst, 0) + 120 * 60 * 1000 > event["decision_ms"]:
            continue
        open_until = [x for x in open_until if x > event["decision_ms"]]
        if len(open_until) >= 3:
            continue
        built = transform(event) if transform else {
            "fill_px": event["fill_px"],
            "stop": float(setup["stop"]),
            "tp1": float(setup["tp_near"]),
            "tp2": float(setup["tp_main"]),
            "path": event["path"],
            "plan": "A",
        }
        if not built:
            continue
        trade = _book_trade(event, built["fill_px"], built["stop"], built["tp1"], built["tp2"], built["path"], built.get("plan") or "A")
        seen.add(event_id)
        cooldown[inst] = event["decision_ms"]
        open_until.append(event["decision_ms"] + int(trade.get("bars") or 96) * BAR_MS["5m"])
        trades.append(trade)
    return trades


def limit_transform(event: dict[str, Any]) -> dict[str, Any] | None:
    """Fill only if price trades through the confirm/retest limit. Touch-only is not a fill."""
    setup = event["setup"]
    side = str(setup["side"])
    limit = float(setup.get("confirm_level") or setup.get("entry") or event["fill_px"])
    m5 = event["m5"]
    idx = next_bar_open_index(m5, event["decision_ms"])
    if idx < 0:
        return None
    fill_i = None
    for i in range(idx, min(int(m5["c"].size), idx + 12)):  # 60 minutes
        high = float(m5["h"][i])
        low = float(m5["l"][i])
        # Trade-through: long needs low strictly below limit; short needs high strictly above.
        if side == "long" and low < limit:
            fill_i = i
            break
        if side == "short" and high > limit:
            fill_i = i
            break
        # Cancel if TP1 prints before any fill.
        tp1 = float(setup["tp_near"])
        if side == "long" and high >= tp1:
            return None
        if side == "short" and low <= tp1:
            return None
    if fill_i is None:
        return None
    path = bt.bars_from(m5, fill_i, bt.HOLD_BARS_5M)
    # Adverse selection: filled at the limit, then the rest of that bar can still stop out.
    return {
        "fill_px": limit,
        "stop": float(setup["stop"]),
        "tp1": float(setup["tp_near"]),
        "tp2": float(setup["tp_main"]),
        "path": path,
        "plan": "A",
    }


def widen_stop_transform(event: dict[str, Any]) -> dict[str, Any]:
    setup = event["setup"]
    side = str(setup["side"])
    fill = float(event["fill_px"])
    atr = float(event["atr1h"] or 0.0)
    stop = float(setup["stop"])
    min_dist = 1.5 * atr
    if side == "long":
        stop = min(stop, fill - min_dist)
        risk = fill - stop
        tp1 = fill + 1.2 * risk
        tp2 = fill + 2.4 * risk
    else:
        stop = max(stop, fill + min_dist)
        risk = stop - fill
        tp1 = fill - 1.2 * risk
        tp2 = fill - 2.4 * risk
    return {"fill_px": fill, "stop": stop, "tp1": tp1, "tp2": tp2, "path": event["path"], "plan": "A"}


def simple_baseline_events(fold: dict[str, Any], market: dict[str, Any]) -> list[dict[str, Any]]:
    """4H EMA trend plus 1H EMA20 pullback. No composite score."""
    start_ms = int(fold["start_ms"])
    end_ms = int(fold["end_ms"])
    books = market["books"]
    pre = market["pre"]
    stamps = [float(ts) for ts in market["btc_1h"]["ts"] if start_ms <= float(ts) < end_ms]
    events = []
    cache: dict[tuple[str, str, int], dict[str, Any]] = {}

    def analyze(inst: str, bar: str, idx: int, vwap: int) -> dict[str, Any]:
        key = (inst, bar, idx)
        if key not in cache:
            cache[key] = bt.analyze_precomputed(pre[inst][bar], idx, vwap)
        return cache[key]

    for ts in stamps:
        decision_ms = ts + BAR_MS["1H"]
        for inst in bt.SYMBOLS:
            i1h = last_closed_index(books[inst]["1H"], "1H", decision_ms)
            i4h = last_closed_index(books[inst]["4H"], "4H", decision_ms)
            if i1h < 60 or i4h < 0:
                continue
            h4 = analyze(inst, "4H", i4h, 6)
            h1 = analyze(inst, "1H", i1h, 24)
            if not (h4.get("ok") and h1.get("ok")):
                continue
            series = h1.get("_series") or {}
            close = series.get("close")
            low = series.get("low")
            high = series.get("high")
            ema20 = series.get("ema20")
            if close is None or ema20 is None or close.size < 3:
                continue
            side = None
            if h4.get("trend") == "bull" and float(low[-1]) <= float(ema20[-1]) * 1.003 and float(close[-1]) >= float(ema20[-1]):
                side = "long"
            elif h4.get("trend") == "bear" and float(high[-1]) >= float(ema20[-1]) * 0.997 and float(close[-1]) <= float(ema20[-1]):
                side = "short"
            if not side:
                continue
            path, lower, fill_px, fill_ts, fill_state = bt.path_after_fill(books[inst]["5m"], None, decision_ms)
            if fill_state != "simulated" or fill_px is None or not path:
                continue
            atr = float(h1.get("atr") or 0.0)
            if atr <= 0:
                continue
            if side == "long":
                stop = fill_px - 1.5 * atr
                tp1 = fill_px + 1.8 * atr
                tp2 = fill_px + 3.6 * atr
            else:
                stop = fill_px + 1.5 * atr
                tp1 = fill_px - 1.8 * atr
                tp2 = fill_px - 3.6 * atr
            setup = {
                "side": side,
                "mode": "BASE",
                "entry": float(h1["close"]),
                "stop": stop,
                "tp_near": tp1,
                "tp_main": tp2,
                "confirm_level": float(h1.get("ema20") or h1["close"]),
                "event_id": f"{inst}|{side}|BASE|{int(decision_ms)}",
                "rr_near": 1.2,
                "anti_chase_distance": 0.0,
            }
            events.append(
                {
                    "fold": fold["name"],
                    "decision_ms": decision_ms,
                    "instId": inst,
                    "setup": setup,
                    "regime": h4.get("trend"),
                    "btc_aligned": True,
                    "hour": _hour(decision_ms),
                    "atr1h": atr,
                    "fill_px": fill_px,
                    "fill_ts": fill_ts,
                    "path": path,
                    "lower": lower,
                    "stop_atr": 1.5,
                    "chase": 0.0,
                    "rr_near": 1.2,
                    "m5": books[inst]["5m"],
                }
            )
    return events


def bucket_table(trades: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in trades:
        groups[str(trade.get(key))].append(trade)
    out = {}
    for name, rows in sorted(groups.items(), key=lambda item: item[0]):
        out[name] = bt.summarize(rows, 1.0, len(rows), opportunities=len(rows))
    return out


def diagnose(trades: list[dict[str, Any]]) -> dict[str, Any]:
    def rr_bucket(trade: dict[str, Any]) -> str:
        rr = float(trade.get("rr_near") or 0.0)
        if rr < 1.0:
            return "rr_<1"
        if rr < 1.5:
            return "rr_1_1.5"
        return "rr_>=1.5"

    def stop_bucket(trade: dict[str, Any]) -> str:
        dist = trade.get("stop_atr")
        if dist is None:
            return "na"
        if dist < 1.0:
            return "stop_<1atr"
        if dist < 1.5:
            return "stop_1_1.5atr"
        return "stop_>=1.5atr"

    def chase_bucket(trade: dict[str, Any]) -> str:
        chase = float(trade.get("chase") or 0.0)
        if chase <= 0.8:
            return "chase_normal"
        if chase <= 1.2:
            return "chase_penalty"
        return "chase_wait_or_more"

    tagged = []
    for trade in trades:
        row = dict(trade)
        row["rr_bucket"] = rr_bucket(trade)
        row["stop_bucket"] = stop_bucket(trade)
        row["chase_bucket"] = chase_bucket(trade)
        tagged.append(row)
    mfe = [float(t["mfe_r"]) for t in trades if t.get("mfe_r") is not None]
    mae = [float(t["mae_r"]) for t in trades if t.get("mae_r") is not None]
    cost = [float(t.get("cost_r") or 0.0) for t in trades]
    return {
        "n": len(trades),
        "by_mode": bucket_table(tagged, "mode"),
        "by_side": bucket_table(tagged, "side"),
        "by_regime": bucket_table(tagged, "regime"),
        "by_hour": bucket_table(tagged, "hour"),
        "by_coin": bucket_table(tagged, "instId"),
        "by_btc_aligned": bucket_table(tagged, "btc_aligned"),
        "by_rr": bucket_table(tagged, "rr_bucket"),
        "by_stop_atr": bucket_table(tagged, "stop_bucket"),
        "by_chase": bucket_table(tagged, "chase_bucket"),
        "avg_mfe_r": None if not mfe else round(sum(mfe) / len(mfe), 4),
        "avg_mae_r": None if not mae else round(sum(mae) / len(mae), 4),
        "tp1_too_close_share": None if not mfe else round(sum(1 for x in mfe if x >= 1.2) / len(mfe), 4),
        "avg_cost_r": None if not cost else round(sum(cost) / len(cost), 4),
    }


def fold_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    return bt.summarize(trades, 1.0, len(trades), opportunities=len(trades))


def pooled_trades(by_fold: dict[str, list[dict[str, Any]]], names: list[str]) -> dict[str, Any]:
    rows = [t for name in names for t in by_fold.get(name) or []]
    return fold_stats(rows)


def verdict(by_fold: dict[str, dict[str, Any]], pooled: dict[str, Any], holdout: dict[str, Any]) -> dict[str, Any]:
    fold_avg = [by_fold[name].get("avg_r_after_cost") for name in ("WF1", "WF2", "WF3")]
    positive_folds = sum(1 for x in fold_avg if x is not None and x > 0)
    vals = [x for x in fold_avg if x is not None]
    median = sorted(vals)[len(vals) // 2] if vals else None
    research_ok = (
        positive_folds >= 2
        and median is not None
        and median > 0
        and (pooled.get("profit_factor") or 0) >= 1.30
        and (pooled.get("avg_r_after_cost") or -999) >= 0.10
        and (pooled.get("trades") or 0) >= 40
    )
    holdout_ok = (holdout.get("avg_r_after_cost") or -999) > 0 and (holdout.get("profit_factor") or 0) >= 1.0
    return {
        "positive_folds": positive_folds,
        "median_fold_avg_r": median,
        "research_pass": research_ok,
        "holdout_pass": holdout_ok,
        "robust": bool(research_ok and holdout_ok),
    }


def main() -> int:
    cfg = load_config()
    print("Loading cached market data...", flush=True)
    market = bt.load_market(FOLDS[0]["start_ms"], FOLDS[-1]["end_ms"], fetch_1m=False)
    collected_15: dict[str, list[dict[str, Any]]] = {}
    collected_1h: dict[str, list[dict[str, Any]]] = {}
    collected_base: dict[str, list[dict[str, Any]]] = {}
    for fold in FOLDS:
        print("collect", fold["name"], flush=True)
        collected_15[fold["name"]] = collect_fold(fold, market, cfg, "15m")
        collected_1h[fold["name"]] = collect_fold(fold, market, cfg, "1H")
        collected_base[fold["name"]] = simple_baseline_events(fold, market)

    # WF1-only choices for H7/H8. Holdout is not consulted.
    wf1_base = replay(collected_15["WF1"], lambda e: True)
    hour_avg: dict[int, list[float]] = defaultdict(list)
    for trade in wf1_base:
        if trade.get("r") is not None and not trade.get("ambiguous"):
            hour_avg[int(trade["hour"])].append(float(trade["r"]))
    worst_hours = [h for h, _ in sorted(((h, sum(v) / len(v)) for h, v in hour_avg.items() if v), key=lambda item: item[1])[:4]]
    side_avg = {}
    for side in ("long", "short"):
        rs = [float(t["r"]) for t in wf1_base if t.get("side") == side and t.get("r") is not None and not t.get("ambiguous")]
        side_avg[side] = None if not rs else sum(rs) / len(rs)
    chosen_side = "long" if (side_avg.get("long") or -999) >= (side_avg.get("short") or -999) else "short"

    hypotheses = {
        "BASE_V5D_FIXED": lambda fold: replay(collected_15[fold], lambda e: True),
        "H1_BTC_ALIGN": lambda fold: replay(collected_15[fold], lambda e: bool(e["btc_aligned"])),
        "H2_STRONG_TREND": lambda fold: replay(collected_15[fold], lambda e: e["regime"] in {"strong_bull", "strong_bear"}),
        "H3_1H_ENTRY": lambda fold: replay(collected_1h[fold], lambda e: True),
        "H4_WIDE_STOP": lambda fold: replay(collected_15[fold], lambda e: True, widen_stop_transform),
        "H5_EXIT_B": lambda fold: replay(collected_15[fold], lambda e: True, lambda e: {"fill_px": e["fill_px"], "stop": float(e["setup"]["stop"]), "tp1": float(e["setup"]["tp_near"]), "tp2": float(e["setup"]["tp_main"]), "path": e["path"], "plan": "B"}),
        "H6_LIMIT_RETEST": lambda fold: replay(collected_15[fold], lambda e: True, limit_transform),
        "H7_SKIP_WORST_HOURS": lambda fold: replay(collected_15[fold], lambda e: int(e["hour"]) not in set(worst_hours)),
        "H8_ONE_SIDE": lambda fold: replay(collected_15[fold], lambda e: e["setup"].get("side") == chosen_side),
        "H9_LIQUID_ONLY": lambda fold: replay(collected_15[fold], lambda e: e["instId"] in LIQUID),
        "H10_SIMPLE_BASELINE": lambda fold: replay(collected_base[fold], lambda e: True),
    }

    results = {}
    research_trades = {}
    for name, fn in hypotheses.items():
        print("hypothesis", name, flush=True)
        by_fold_trades = {fold["name"]: fn(fold["name"]) for fold in FOLDS}
        by_fold = {fold: fold_stats(trades) for fold, trades in by_fold_trades.items()}
        pooled = pooled_trades(by_fold_trades, ["WF1", "WF2", "WF3"])
        holdout = by_fold["OLD_HOLDOUT"]
        results[name] = {
            "folds": by_fold,
            "pooled_wf": pooled,
            "holdout": holdout,
            "verdict": verdict(by_fold, pooled, holdout),
        }
        if name == "BASE_V5D_FIXED":
            research_trades = {k: v for k, v in by_fold_trades.items() if k != "OLD_HOLDOUT"}

    diag_trades = [t for rows in research_trades.values() for t in rows]
    # Attach cost_r if missing.
    for trade in diag_trades:
        if trade.get("cost_r") is None and trade.get("fill_px") and trade.get("stop_atr") is not None:
            pass
    out = {
        "generated_at": sc.utc_iso(),
        "preregistered": "docs/V5F_PREREGISTER.md",
        "hypotheses_tried": 10,
        "baseline_included": True,
        "wf1_worst_hours": worst_hours,
        "wf1_side_avg": side_avg,
        "h8_chosen_side": chosen_side,
        "diagnostics_wf_only": diagnose(diag_trades),
        "results": results,
        "untouched_recent_slice": "unavailable_already_seen",
        "notes": [
            "OLD_HOLDOUT was not used to choose hours, side, or any other rule.",
            "No untouched 4-6 week slice exists on 2026-12-29 after the previous report.",
            "Formal scanner remains V5-D.",
        ],
    }
    with open("optimize_results.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=True, indent=2, default=str)
    summary = {
        name: {
            "pooled_n": row["pooled_wf"].get("trades"),
            "pooled_pf": row["pooled_wf"].get("profit_factor"),
            "pooled_avg_r": row["pooled_wf"].get("avg_r_after_cost"),
            "holdout_avg_r": row["holdout"].get("avg_r_after_cost"),
            "robust": row["verdict"]["robust"],
        }
        for name, row in results.items()
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
