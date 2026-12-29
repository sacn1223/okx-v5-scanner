"""Append-only rejected/accepted signal ledger. No account or API secrets."""

from __future__ import annotations

import json
import os
from typing import Any

LEDGER_PATH = os.path.join("state", "signal_ledger.jsonl")
FOLLOWUP_PATH = os.path.join("state", "signal_followups.jsonl")
INDEX_PATH = os.path.join("state", "signal_index.json")
HORIZONS_SEC = {"1h": 3600, "2h": 7200, "4h": 14400, "8h": 28800}

PRIVATE_KEYS = {
    "equity",
    "usdt_eq",
    "total_eq",
    "api_key",
    "secret",
    "passphrase",
    "webhook",
    "balance",
    "availEq",
    "cashBal",
}


def _scrub(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _scrub(v) for k, v in obj.items() if str(k) not in PRIVATE_KEYS}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _append_jsonl(path: str, row: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_scrub(row), ensure_ascii=True, separators=(",", ":"), sort_keys=True))
        fh.write("\n")


def load_index() -> dict[str, Any]:
    empty = {"seen": {}, "open": {}}
    try:
        with open(INDEX_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            empty["seen"] = data.get("seen") or {}
            empty["open"] = data.get("open") or {}
    except (OSError, json.JSONDecodeError):
        pass
    return empty


def save_index(index: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(INDEX_PATH), exist_ok=True)
    tmp = INDEX_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    os.replace(tmp, INDEX_PATH)


def opportunity_id(row: dict[str, Any]) -> str:
    setup = row.get("setup") or {}
    level = setup.get("confirm_level") or setup.get("entry") or 0.0
    try:
        level_key = f"{float(level):.6g}"
    except (TypeError, ValueError):
        level_key = "na"
    return "|".join(
        [
            str(row.get("instId") or ""),
            str(setup.get("side") or row.get("side") or ""),
            str(setup.get("mode") or row.get("mode") or ""),
            str(row.get("status") or ""),
            level_key,
        ]
    )


def record_scan_candidates(results: list[dict[str, Any]], version: str, now: int, extra: dict[str, Any] | None = None) -> int:
    index = load_index()
    written = 0
    extra = extra or {}
    for row in results:
        setup = row.get("setup") or {}
        if not setup and row.get("status") in {None, "NO_SETUP", "INSUFFICIENT_BARS", "ERROR"}:
            if row.get("status") not in {"INSUFFICIENT_BARS", "ERROR"}:
                continue
        oid = opportunity_id(row)
        last_seen = int((index.get("seen") or {}).get(oid) or 0)
        if last_seen and now - last_seen < 8 * 3600:
            continue
        record = {
            "id": oid,
            "ts": now,
            "version": version,
            "instId": row.get("instId"),
            "side": setup.get("side"),
            "mode": setup.get("mode"),
            "status": row.get("status"),
            "ready": bool(row.get("ready")),
            "shadow": bool(row.get("shadow")),
            "watchlist": bool(row.get("watchlist")),
            "notified": bool(row.get("notified")),
            "score": setup.get("composite_score"),
            "score_raw": setup.get("composite_score_raw"),
            "score_breakdown": setup.get("score_breakdown"),
            "entry": setup.get("entry"),
            "stop": setup.get("stop"),
            "tp1": setup.get("tp_near"),
            "tp_main": setup.get("tp_main"),
            "rr_near": setup.get("rr_near"),
            "rr_main": setup.get("rr_main"),
            "reject_reasons": row.get("reject_reasons") or setup.get("reject_reasons") or [],
            "indicators": row.get("indicators"),
            "smart_money": row.get("smart_money"),
            "plans": row.get("plans"),
            "regime": row.get("regime"),
            **extra,
        }
        _append_jsonl(LEDGER_PATH, record)
        index.setdefault("seen", {})[oid] = now
        if setup.get("entry") and setup.get("stop"):
            index.setdefault("open", {})[oid] = {
                "ts": now,
                "instId": row.get("instId"),
                "side": setup.get("side"),
                "entry": setup.get("entry"),
                "stop": setup.get("stop"),
                "tp1": setup.get("tp_near"),
                "tp_main": setup.get("tp_main"),
                "filled": False,
                "fill_state": "unfilled",
                "fill_ts": None,
                "fill_px": None,
                "first_exit": None,
                "first_exit_ts": None,
                "mfe_r": None,
                "mae_r": None,
                "last_path_ts": now,
                "data_gap": False,
                "horizons_done": [],
            }
        written += 1
    save_index(index)
    return written


def _first_hit(side: str, high: float, low: float, stop: float, tp1: float, tp_main: float) -> str | None:
    hit_stop = (low <= stop) if side == "long" else (high >= stop)
    hit_tp1 = (high >= tp1) if side == "long" else (low <= tp1)
    hit_main = (high >= tp_main) if side == "long" else (low <= tp_main)
    if hit_stop and (hit_tp1 or hit_main):
        return "ambiguous"
    if hit_stop:
        return "stop"
    # Plan A / tracking first target is TP1 even if TP2 printed on the same bar.
    if hit_tp1:
        return "tp1"
    if hit_main:
        return "tp_main"
    return None


def apply_candle_path(item: dict[str, Any], candles: list[dict[str, float]]) -> dict[str, Any]:
    """Walk completed 1m candles in time order and freeze the first exit."""
    side = str(item.get("side") or "long")
    entry = float(item.get("entry") or 0.0)
    stop = float(item.get("stop") or 0.0)
    tp1 = float(item.get("tp1") or 0.0)
    tp_main = float(item.get("tp_main") or 0.0)
    risk = abs(entry - stop) if entry and stop else 0.0
    mfe_r = item.get("mfe_r")
    mae_r = item.get("mae_r")
    for bar in candles:
        high = float(bar["high"])
        low = float(bar["low"])
        ts = int(bar["ts"])
        if risk > 0:
            bar_mfe = ((high - entry) / risk) if side == "long" else ((entry - low) / risk)
            bar_mae = ((entry - low) / risk) if side == "long" else ((high - entry) / risk)
            mfe_r = bar_mfe if mfe_r is None else max(float(mfe_r), bar_mfe)
            mae_r = bar_mae if mae_r is None else max(float(mae_r), bar_mae)
        if item.get("fill_state") in {None, "unfilled"}:
            # Simulated fill is the first completed path bar open. Real fills stay untouched.
            fill_px = bar.get("open")
            if fill_px is None:
                item["data_gap"] = True
                item["gap_reason"] = "missing_open_no_invented_price"
                continue
            item["fill_state"] = "simulated"
            item["filled"] = True
            item["fill_ts"] = ts
            item["fill_px"] = float(fill_px)
        if item.get("first_exit"):
            item["post_exit_high"] = high
            item["post_exit_low"] = low
            continue
        # Never score TP/SL from prices printed before the simulated fill.
        if item.get("fill_ts") is not None and ts < int(item.get("fill_ts") or 0):
            continue
        hit = _first_hit(side, high, low, stop, tp1, tp_main) if stop and tp1 and tp_main else None
        if hit:
            item["first_exit"] = hit
            item["first_exit_ts"] = ts
            if hit == "ambiguous":
                item["r_conservative"] = -1.0
                item["r_optimistic"] = abs(tp1 - entry) / risk if risk else None
    item["mfe_r"] = None if mfe_r is None else round(float(mfe_r), 4)
    item["mae_r"] = None if mae_r is None else round(float(mae_r), 4)
    return item


def update_followups(
    price_map: dict[str, dict[str, float]],
    now: int,
    candle_paths: dict[str, list[dict[str, float]]] | None = None,
    gaps: dict[str, str] | None = None,
) -> int:
    index = load_index()
    open_map = dict(index.get("open") or {})
    updated = 0
    remaining: dict[str, Any] = {}
    candle_paths = candle_paths or {}
    gaps = gaps or {}
    for oid, item in open_map.items():
        inst = str(item.get("instId") or "")
        if inst in gaps:
            item["data_gap"] = True
            item["gap_reason"] = gaps[inst]
        path = candle_paths.get(inst) or []
        if path:
            last_path_ts = int(item.get("last_path_ts") or item.get("ts") or 0)
            fresh = [bar for bar in path if int(bar["ts"]) > last_path_ts]
            apply_candle_path(item, fresh)
            if fresh:
                item["last_path_ts"] = int(fresh[-1]["ts"])
        elif inst not in price_map and (item.get("fill_state") or "unfilled") == "unfilled":
            item["fill_state"] = "unfilled"
        px = price_map.get(inst) or {}
        last = float(px.get("last") or 0.0) if px else 0.0
        side = str(item.get("side") or "long")
        entry = float(item.get("entry") or 0.0)
        stop = float(item.get("stop") or 0.0)
        age = now - int(item.get("ts") or now)
        done = list(item.get("horizons_done") or [])
        wrote_horizon = False
        for name, horizon in HORIZONS_SEC.items():
            if name in done or age < horizon:
                continue
            outcome = item.get("first_exit") or "open"
            counted_win = outcome in {"tp1", "tp_main"} and item.get("fill_state") != "unfilled"
            if outcome == "ambiguous" or item.get("data_gap"):
                counted_win = False
            _append_jsonl(
                FOLLOWUP_PATH,
                {
                    "id": oid,
                    "horizon": name,
                    "ts": now,
                    "instId": inst,
                    "last": last or None,
                    "mfe_r": item.get("mfe_r"),
                    "mae_r": item.get("mae_r"),
                    "first_hit": outcome,
                    "first_exit_ts": item.get("first_exit_ts"),
                    "fill_state": item.get("fill_state") or "unfilled",
                    "fill_ts": item.get("fill_ts"),
                    "fill_px": item.get("fill_px"),
                    "counted_as_win": counted_win,
                    "unfilled": (item.get("fill_state") or "unfilled") == "unfilled",
                    "data_gap": bool(item.get("data_gap")),
                    "post_exit_note": "first exit is permanent; later rebound cannot flip a stop into a win",
                },
            )
            done.append(name)
            wrote_horizon = True
            updated += 1
        item["horizons_done"] = done
        if wrote_horizon and len(done) >= len(HORIZONS_SEC):
            continue
        remaining[oid] = item
    index["open"] = remaining
    save_index(index)
    return updated


def open_track_symbols() -> list[str]:
    index = load_index()
    symbols = []
    for item in (index.get("open") or {}).values():
        inst = str(item.get("instId") or "")
        if inst and inst not in symbols:
            symbols.append(inst)
    return symbols
