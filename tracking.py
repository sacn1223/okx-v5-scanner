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
                "horizons_done": [],
            }
        written += 1
    save_index(index)
    return written


def _first_hit(side: str, high: float, low: float, stop: float, tp1: float, tp_main: float) -> str | None:
    hit_stop = (low <= stop) if side == "long" else (high >= stop)
    hit_tp1 = (high >= tp1) if side == "long" else (low <= tp1)
    hit_main = (high >= tp_main) if side == "long" else (low <= tp_main)
    hits = [name for name, flag in (("stop", hit_stop), ("tp1", hit_tp1), ("tp_main", hit_main)) if flag]
    if len(hits) > 1:
        return "ambiguous"
    if hits:
        return hits[0]
    return None


def update_followups(price_map: dict[str, dict[str, float]], now: int) -> int:
    index = load_index()
    open_map = dict(index.get("open") or {})
    updated = 0
    remaining: dict[str, Any] = {}
    for oid, item in open_map.items():
        inst = str(item.get("instId") or "")
        px = price_map.get(inst) or {}
        last = float(px.get("last") or 0.0)
        high = float(px.get("high") or last)
        low = float(px.get("low") or last)
        if last <= 0:
            remaining[oid] = item
            continue
        side = str(item.get("side") or "long")
        entry = float(item.get("entry") or 0.0)
        stop = float(item.get("stop") or 0.0)
        tp1 = float(item.get("tp1") or 0.0)
        tp_main = float(item.get("tp_main") or 0.0)
        age = now - int(item.get("ts") or now)
        mfe = ((high - entry) / entry) if side == "long" else ((entry - low) / entry)
        mae = ((entry - low) / entry) if side == "long" else ((high - entry) / entry)
        risk = abs(entry - stop) if entry and stop else 0.0
        mfe_r = ((high - entry) / risk) if side == "long" and risk > 0 else (((entry - low) / risk) if risk > 0 else None)
        mae_r = ((entry - low) / risk) if side == "long" and risk > 0 else (((high - entry) / risk) if risk > 0 else None)
        hit = _first_hit(side, high, low, stop, tp1, tp_main) if stop and tp1 and tp_main else None
        done = list(item.get("horizons_done") or [])
        wrote_horizon = False
        for name, horizon in HORIZONS_SEC.items():
            if name in done or age < horizon:
                continue
            outcome = hit or "open"
            if outcome == "ambiguous":
                counted_win = False
            else:
                counted_win = outcome in {"tp1", "tp_main"}
            _append_jsonl(
                FOLLOWUP_PATH,
                {
                    "id": oid,
                    "horizon": name,
                    "ts": now,
                    "instId": inst,
                    "last": last,
                    "mfe_pct": None if mfe is None else round(mfe, 6),
                    "mae_pct": None if mae is None else round(mae, 6),
                    "mfe_r": None if mfe_r is None else round(float(mfe_r), 4),
                    "mae_r": None if mae_r is None else round(float(mae_r), 4),
                    "first_hit": outcome,
                    "counted_as_win": counted_win,
                    "unfilled": not bool(item.get("filled")),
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
