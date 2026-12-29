"""Run timing, data freshness, stale-signal guards, and a local concurrency lock."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any

RUN_META_PATH = os.path.join("state", "run_meta.json")
LOCK_PATH = os.path.join("state", "run.lock")
GAP_ANOMALY_SEC = 10 * 60
LOCK_STALE_SEC = 12 * 60
M15_STALE_SEC = 30 * 60
H1_STALE_SEC = 90 * 60
TICKER_STALE_SEC = 120


def utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def load_run_meta() -> dict[str, Any]:
    empty = {
        "last_run_started_at": None,
        "last_success_scan_at": None,
        "last_success_unix": 0,
        "last_gap_sec": None,
        "gap_anomaly": False,
    }
    try:
        with open(RUN_META_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            empty.update(data)
    except (OSError, json.JSONDecodeError):
        pass
    return empty


def save_run_meta(meta: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(RUN_META_PATH), exist_ok=True)
    tmp = RUN_META_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    os.replace(tmp, RUN_META_PATH)


def mark_run_start(now: int | None = None) -> dict[str, Any]:
    now = int(now if now is not None else time.time())
    meta = load_run_meta()
    last_success = int(meta.get("last_success_unix") or 0)
    gap = None if last_success <= 0 else max(0, now - last_success)
    meta["last_run_started_at"] = utc_iso()
    meta["last_run_started_unix"] = now
    meta["last_gap_sec"] = gap
    meta["gap_anomaly"] = bool(gap is not None and gap > GAP_ANOMALY_SEC)
    save_run_meta(meta)
    return meta


def mark_run_success(now: int | None = None) -> dict[str, Any]:
    now = int(now if now is not None else time.time())
    meta = load_run_meta()
    meta["last_success_scan_at"] = utc_iso()
    meta["last_success_unix"] = now
    save_run_meta(meta)
    return meta


def last_completed_bar_age_sec(candles: dict[str, Any], bar_ms: int, now_ms: int | None = None) -> float | None:
    ts = candles.get("ts")
    confirm = candles.get("confirm")
    if ts is None or getattr(ts, "size", 0) == 0:
        return None
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    idx = int(ts.size) - 1
    if confirm is not None and getattr(confirm, "size", 0) == ts.size:
        completed = [i for i in range(int(ts.size)) if float(confirm[i]) >= 1.0]
        if completed:
            idx = completed[-1]
        elif ts.size > 1:
            idx = int(ts.size) - 2
    close_ms = int(ts[idx]) + int(bar_ms)
    return max(0.0, (now_ms - close_ms) / 1000.0)


def assess_market_freshness(
    m15_raw: dict[str, Any],
    h1_raw: dict[str, Any],
    ticker_age_sec: float | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    m15_age = last_completed_bar_age_sec(m15_raw, 15 * 60 * 1000, now_ms=now_ms)
    h1_age = last_completed_bar_age_sec(h1_raw, 60 * 60 * 1000, now_ms=now_ms)
    stale_reasons: list[str] = []
    if m15_age is None:
        stale_reasons.append("missing_15m_candles")
    elif m15_age > M15_STALE_SEC:
        stale_reasons.append("stale_15m_candles")
    if h1_age is None:
        stale_reasons.append("missing_1h_candles")
    elif h1_age > H1_STALE_SEC:
        stale_reasons.append("stale_1h_candles")
    if ticker_age_sec is not None and ticker_age_sec > TICKER_STALE_SEC:
        stale_reasons.append("stale_ticker")
    return {
        "m15_age_sec": None if m15_age is None else round(m15_age, 3),
        "h1_age_sec": None if h1_age is None else round(h1_age, 3),
        "ticker_age_sec": ticker_age_sec,
        "fresh": not stale_reasons,
        "stale_reasons": stale_reasons,
    }


def acquire_run_lock(now: int | None = None) -> bool:
    now = int(now if now is not None else time.time())
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    if os.path.exists(LOCK_PATH):
        try:
            with open(LOCK_PATH, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            started = int(payload.get("started_unix") or 0)
            if started > 0 and now - started < LOCK_STALE_SEC:
                return False
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
    tmp = LOCK_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"started_unix": now, "pid": os.getpid(), "started_at": utc_iso()}, fh)
    os.replace(tmp, LOCK_PATH)
    return True


def release_run_lock() -> None:
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass
