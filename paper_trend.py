#!/usr/bin/env python3
"""Forward paper tracker for preregistered S1a and S2b. Public candles only. No orders."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

import numpy as np
import requests

import scanner as sc

OKX = "https://www.okx.com"
SYMBOLS = [
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "XRP-USDT-SWAP",
    "DOGE-USDT-SWAP",
    "BNB-USDT-SWAP",
]
DAY_MS = 24 * 60 * 60 * 1000
TAKER_RT = 0.0010
SLIP_RT = 0.0004
COST_RT = TAKER_RT + SLIP_RT
STATE_PATH = os.path.join("paper", "trend_state.json")
LEDGER_PATH = os.path.join("paper", "trend_ledger.jsonl")
SUMMARY_PATH = os.path.join("paper", "summary.json")
START_DATE = os.environ.get("PAPER_START_DATE") or "2026-12-29"


def utc_iso(ts_ms: int | float | None = None) -> str:
    if ts_ms is None:
        dt = datetime.now(timezone.utc)
    else:
        dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def start_ms() -> int:
    dt = datetime.strptime(START_DATE, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _get(path: str, params: dict[str, Any]) -> list[Any]:
    resp = requests.get(OKX + path, params=params, timeout=20)
    data = resp.json()
    if str(data.get("code")) != "0":
        raise RuntimeError(f"public {path} failed")
    rows = data.get("data") or []
    return rows if isinstance(rows, list) else []


def fetch_daily(inst: str, limit_pages: int = 4) -> dict[str, np.ndarray]:
    rows: list[Any] = []
    after = None
    for _ in range(limit_pages):
        params: dict[str, Any] = {"instId": inst, "bar": "1D", "limit": "300"}
        if after:
            params["after"] = after
        chunk = _get("/api/v5/market/history-candles", params)
        if not chunk:
            break
        rows.extend(chunk)
        after = str(chunk[-1][0])
    return sc.parse_candles(rows)


def fetch_funding(inst: str) -> list[tuple[int, float]]:
    try:
        rows = _get("/api/v5/public/funding-rate-history", {"instId": inst, "limit": "100"})
    except Exception:
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        out.append((int(row.get("fundingTime") or 0), float(row.get("realizedRate") or row.get("fundingRate") or 0.0)))
    out.sort()
    return out


def closed_view(candles: dict[str, np.ndarray], now_ms: int) -> dict[str, np.ndarray]:
    """Keep only confirmed bars whose close time is already <= now. OKX ts is the open."""
    if candles["ts"].size == 0:
        return candles
    confirm = candles.get("confirm")
    mask = (candles["ts"] + DAY_MS) <= now_ms
    if confirm is not None and confirm.size == candles["ts"].size:
        mask = mask & (confirm >= 1.0)
    return {k: v[mask] for k, v in candles.items()}


def s1a_signal(close: np.ndarray, idx: int, lookback: int = 365) -> str | None:
    if idx < lookback or idx >= int(close.size):
        return None
    past = float(close[idx] / close[idx - lookback] - 1.0)
    if past > 0:
        return "long"
    if past < 0:
        return "short"
    return None


def s2b_entry(high: np.ndarray, low: np.ndarray, close: np.ndarray, idx: int, entry_n: int = 55) -> str | None:
    if idx < entry_n:
        return None
    hh = float(np.max(high[idx - entry_n : idx]))
    ll = float(np.min(low[idx - entry_n : idx]))
    if float(close[idx]) > hh:
        return "long"
    if float(close[idx]) < ll:
        return "short"
    return None


def s2b_exit(side: str, high: np.ndarray, low: np.ndarray, close: np.ndarray, idx: int, stop: float, exit_n: int = 20) -> bool:
    if idx < exit_n:
        return False
    if side == "long":
        return bool(float(low[idx]) <= stop or float(close[idx]) < float(np.min(low[idx - exit_n : idx])))
    return bool(float(high[idx]) >= stop or float(close[idx]) > float(np.max(high[idx - exit_n : idx])))


def funding_cost(side: str, entry_ms: int, exit_ms: int, rows: list[tuple[int, float]]) -> tuple[float, str]:
    if not rows:
        return 0.0, "missing"
    cost = 0.0
    used = 0
    for ts, rate in rows:
        if ts <= entry_ms or ts > exit_ms:
            continue
        # Positive funding: long pays, short receives.
        cost += rate if side == "long" else -rate
        used += 1
    if used == 0:
        return 0.0, "none_in_hold"
    return cost, "applied"


def net_pct(side: str, entry: float, exit_px: float, funding: float) -> float:
    raw = (exit_px - entry) / entry if side == "long" else (entry - exit_px) / entry
    return raw - COST_RT - funding


def load_state() -> dict[str, Any]:
    empty = {
        "start_date": START_DATE,
        "last_close_ms": None,
        "positions": {},
        "closed": [],
        "seen": [],
        "gaps": [],
    }
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            empty.update(data)
    except (OSError, json.JSONDecodeError):
        pass
    return empty


def save_json(path: str, payload: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=True, indent=2, sort_keys=True)
    os.replace(tmp, path)


def append_ledger(row: dict[str, Any], seen: set[str]) -> bool:
    key = str(row["event_id"])
    if key in seen:
        return False
    os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
    with open(LEDGER_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n")
    seen.add(key)
    return True


def next_bar_after(candles: dict[str, np.ndarray], close_ms: int) -> dict[str, float] | None:
    """The fill bar is the daily bar that opens at the decision close. It may still be unconfirmed."""
    ts = candles["ts"]
    idx = int(np.searchsorted(ts, close_ms, side="left"))
    if idx >= int(ts.size) or int(ts[idx]) != int(close_ms):
        return None
    return {
        "ts": float(ts[idx]),
        "open": float(candles["o"][idx]),
        "high": float(candles["h"][idx]),
        "low": float(candles["l"][idx]),
        "close": float(candles["c"][idx]),
    }


def process_day(
    state: dict[str, Any],
    books: dict[str, dict[str, np.ndarray]],
    raw_books: dict[str, dict[str, np.ndarray]],
    funding: dict[str, list[tuple[int, float]]],
    decision_idx_by_coin: dict[str, int],
    decision_close_ms: int,
    seen: set[str],
) -> None:
    # The caller already limits history. A first-run close just before start midnight is allowed.
    if decision_close_ms <= 0:
        return
    for inst in SYMBOLS:
        closed = books[inst]
        idx = decision_idx_by_coin.get(inst)
        if idx is None:
            state.setdefault("gaps", []).append({"coin": inst, "close_ms": decision_close_ms, "reason": "missing_closed_daily"})
            continue
        fill = next_bar_after(raw_books[inst], decision_close_ms)
        # S1a: non-overlapping 21-day hold, same as the zoo backtest.
        key1 = f"S1a|{inst}"
        pos1 = (state.get("positions") or {}).get(key1)
        if pos1:
            held = int(pos1.get("bars_held") or 0) + 1
            pos1["bars_held"] = held
            if held >= 21 and fill:
                fund, fund_state = funding_cost(pos1["side"], int(pos1["entry_ms"]), decision_close_ms, funding.get(inst) or [])
                pnl = net_pct(pos1["side"], float(pos1["entry"]), float(fill["open"]), fund)
                event = {
                    "event_id": f"close|S1a|{inst}|{decision_close_ms}",
                    "ts": utc_iso(decision_close_ms),
                    "strategy": "S1a",
                    "coin": inst,
                    "side": pos1["side"],
                    "action": "close",
                    "entry": pos1["entry"],
                    "exit": fill["open"],
                    "cost_pct": COST_RT,
                    "funding_pct": fund,
                    "funding_state": fund_state,
                    "net_pct": pnl,
                }
                if append_ledger(event, seen):
                    state.setdefault("closed", []).append(event)
                    state["positions"].pop(key1, None)
        elif fill:
            side = s1a_signal(closed["c"], idx, 365)
            # Rebalance only on the first eligible day and every 21 closed days after start, matching the backtest step.
            anchor = state.get("s1a_anchor_close_ms")
            if not anchor:
                state["s1a_anchor_close_ms"] = decision_close_ms
                anchor = decision_close_ms
            held_days = int(round((decision_close_ms - int(anchor)) / DAY_MS))
            step_ok = held_days % 21 == 0
            if side and step_ok:
                event = {
                    "event_id": f"open|S1a|{inst}|{decision_close_ms}",
                    "ts": utc_iso(decision_close_ms),
                    "strategy": "S1a",
                    "coin": inst,
                    "side": side,
                    "action": "open",
                    "entry": fill["open"],
                    "exit": None,
                    "cost_pct": 0.0,
                    "funding_pct": 0.0,
                    "funding_state": "open",
                    "net_pct": None,
                }
                if append_ledger(event, seen):
                    state.setdefault("positions", {})[key1] = {
                        "strategy": "S1a",
                        "coin": inst,
                        "side": side,
                        "entry": fill["open"],
                        "entry_ms": int(fill["ts"]),
                        "bars_held": 0,
                        "stop": None,
                    }

        # S2b Turtle System 2
        key2 = f"S2b|{inst}"
        pos2 = (state.get("positions") or {}).get(key2)
        atr = sc.atr(closed["h"], closed["l"], closed["c"], 20)
        if pos2:
            if s2b_exit(pos2["side"], closed["h"], closed["l"], closed["c"], idx, float(pos2["stop"])) and fill:
                fund, fund_state = funding_cost(pos2["side"], int(pos2["entry_ms"]), decision_close_ms, funding.get(inst) or [])
                pnl = net_pct(pos2["side"], float(pos2["entry"]), float(fill["open"]), fund)
                event = {
                    "event_id": f"close|S2b|{inst}|{decision_close_ms}",
                    "ts": utc_iso(decision_close_ms),
                    "strategy": "S2b",
                    "coin": inst,
                    "side": pos2["side"],
                    "action": "close",
                    "entry": pos2["entry"],
                    "exit": fill["open"],
                    "cost_pct": COST_RT,
                    "funding_pct": fund,
                    "funding_state": fund_state,
                    "net_pct": pnl,
                }
                if append_ledger(event, seen):
                    state.setdefault("closed", []).append(event)
                    state["positions"].pop(key2, None)
        elif fill and atr[idx] == atr[idx]:
            side = s2b_entry(closed["h"], closed["l"], closed["c"], idx, 55)
            if side:
                entry = float(fill["open"])
                n = float(atr[idx])
                stop = entry - 2.0 * n if side == "long" else entry + 2.0 * n
                event = {
                    "event_id": f"open|S2b|{inst}|{decision_close_ms}",
                    "ts": utc_iso(decision_close_ms),
                    "strategy": "S2b",
                    "coin": inst,
                    "side": side,
                    "action": "open",
                    "entry": entry,
                    "exit": None,
                    "cost_pct": 0.0,
                    "funding_pct": 0.0,
                    "funding_state": "open",
                    "net_pct": None,
                    "stop": stop,
                }
                if append_ledger(event, seen):
                    state.setdefault("positions", {})[key2] = {
                        "strategy": "S2b",
                        "coin": inst,
                        "side": side,
                        "entry": entry,
                        "entry_ms": int(fill["ts"]),
                        "bars_held": 0,
                        "stop": stop,
                    }


def mark_to_market(state: dict[str, Any], raw_books: dict[str, dict[str, np.ndarray]]) -> list[dict[str, Any]]:
    rows = []
    for key, pos in (state.get("positions") or {}).items():
        inst = pos["coin"]
        candles = raw_books.get(inst) or {}
        last = None
        if candles.get("c") is not None and candles["c"].size:
            last = float(candles["c"][-1])
        unreal = None
        if last and pos.get("entry"):
            raw = (last - float(pos["entry"])) / float(pos["entry"])
            if pos["side"] == "short":
                raw = -raw
            unreal = raw
        rows.append(
            {
                "id": key,
                "strategy": pos["strategy"],
                "coin": inst,
                "side": pos["side"],
                "entry": pos["entry"],
                "mark": last,
                "unrealized_pct": None if unreal is None else round(unreal, 6),
            }
        )
    return rows


def build_summary(state: dict[str, Any], marks: list[dict[str, Any]]) -> dict[str, Any]:
    closed = list(state.get("closed") or [])
    by_strategy: dict[str, Any] = {}
    for strategy in ("S1a", "S2b"):
        rows = [r for r in closed if r.get("strategy") == strategy and r.get("net_pct") is not None]
        rets = [float(r["net_pct"]) for r in rows]
        wins = [r for r in rets if r > 0]
        losses = [r for r in rets if r <= 0]
        equity = 0.0
        peak = 0.0
        mdd = 0.0
        for r in rets:
            equity += r
            peak = max(peak, equity)
            mdd = min(mdd, equity - peak)
        gp = sum(wins)
        gl = abs(sum(losses))
        by_strategy[strategy] = {
            "open_positions": [m for m in marks if m["strategy"] == strategy],
            "closed_trades": len(rets),
            "pooled_wr": None if not rets else round(len(wins) / len(rets), 4),
            "pooled_pf": None if gl == 0 else round(gp / gl, 4),
            "cumulative_net_pct": round(sum(rets), 6) if rets else 0.0,
            "mdd": round(mdd, 6),
        }
    return {
        "start_date": state.get("start_date") or START_DATE,
        "strategies": by_strategy,
        "gaps": state.get("gaps") or [],
        "last_updated": utc_iso(),
        "note": "Paper tracking only. No orders, no webhooks, no account data.",
    }


def run(now_ms: int | None = None, books_override: dict[str, dict[str, np.ndarray]] | None = None) -> dict[str, Any]:
    now_ms = int(now_ms if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000)
    raw_books = books_override or {inst: fetch_daily(inst) for inst in SYMBOLS}
    books = {inst: closed_view(raw, now_ms) for inst, raw in raw_books.items()}
    funding = {} if books_override else {inst: fetch_funding(inst) for inst in SYMBOLS}
    state = load_state()
    state["start_date"] = state.get("start_date") or START_DATE
    seen = set(state.get("seen") or [])

    # Process every newly closed daily bar since the last run, but never before start_date.
    closes = sorted({int(ts) + DAY_MS for inst in SYMBOLS for ts in books[inst]["ts"]})
    last = int(state.get("last_close_ms") or 0)
    first_run = state.get("last_close_ms") is None
    latest_close = max((c for c in closes if c <= now_ms), default=0)
    for close_ms in closes:
        if close_ms <= last or close_ms > now_ms:
            continue
        # Forward-only: the first run may use the latest already-closed daily bar,
        # but never replays earlier history. Later runs only take closes on/after start.
        if first_run and close_ms != latest_close:
            continue
        if (not first_run) and close_ms < start_ms():
            continue
        idx_map = {}
        for inst in SYMBOLS:
            ts = books[inst]["ts"]
            hits = np.where(ts + DAY_MS == close_ms)[0]
            if hits.size:
                idx_map[inst] = int(hits[-1])
            else:
                state.setdefault("gaps", []).append({"coin": inst, "close_ms": close_ms, "reason": "gap_no_invented_price"})
        process_day(state, books, raw_books, funding, idx_map, close_ms, seen)
        state["last_close_ms"] = close_ms

    state["seen"] = sorted(seen)
    marks = mark_to_market(state, raw_books)
    summary = build_summary(state, marks)
    save_json(STATE_PATH, state)
    save_json(SUMMARY_PATH, summary)
    return summary


def main() -> int:
    summary = run()
    print(json.dumps(summary, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
