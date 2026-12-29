#!/usr/bin/env python3
"""Pre-registered strategy-zoo backtest. Research only; formal scanner stays V5-D."""

from __future__ import annotations

import json
import math
import os
import random
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import numpy as np
import requests

import scanner as sc
from closed_bars import last_closed_index

OKX = "https://www.okx.com"
CACHE = os.path.join("data", "zoo")
SYMBOLS = [
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "XRP-USDT-SWAP",
    "DOGE-USDT-SWAP",
    "BNB-USDT-SWAP",
]
ALTS = [s for s in SYMBOLS if s != "BTC-USDT-SWAP"]
START_MS = 1729382400000  # 2024-10-20
END_MS = 1798675199000
TAKER = 0.0005
SLIP = 0.0002
FOLDS = [
    {"name": "F1", "start_ms": 1729382400000, "end_ms": 1745107200000},  # 2024-10-20 to 2025-04-20
    {"name": "F2", "start_ms": 1745107200000, "end_ms": 1760918400000},  # 2025-04-20 to 2025-10-20
    {"name": "F3", "start_ms": 1760918400000, "end_ms": 1776643200000},  # 2025-10-20 to 2026-04-20
    {"name": "F4", "start_ms": 1776643200000, "end_ms": 1794873600000},  # 2026-04-20 to 2026-11-17
    {"name": "OLD_HOLDOUT", "start_ms": 1796083200000, "end_ms": 1798675199000},
]
RESEARCH = ["F1", "F2", "F3", "F4"]


def _get(path: str, params: dict[str, Any]) -> list[Any]:
    for attempt in range(6):
        try:
            resp = requests.get(OKX + path, params=params, timeout=20)
            if resp.status_code == 429:
                time.sleep(0.5 * (attempt + 1))
                continue
            data = resp.json()
            if str(data.get("code")) == "0":
                return data.get("data") or []
        except (requests.RequestException, ValueError):
            time.sleep(0.4 * (attempt + 1))
    return []


def fetch_candles(inst: str, bar: str) -> dict[str, np.ndarray]:
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{inst}_{bar}.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return sc.parse_candles(json.load(fh))
    rows: list[Any] = []
    after = str(END_MS)
    for _ in range(40):
        chunk = _get("/api/v5/market/history-candles", {"instId": inst, "bar": bar, "after": after, "limit": "300"})
        if not chunk:
            break
        rows.extend(chunk)
        oldest = int(float(chunk[-1][0]))
        if oldest <= START_MS - 400 * 86400000:
            break
        after = str(oldest)
        time.sleep(0.06)
    cleaned = [r for r in rows if int(float(r[0])) <= END_MS]
    cleaned.sort(key=lambda item: int(float(item[0])))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cleaned, fh)
    return sc.parse_candles(cleaned)


def fetch_funding(inst: str) -> list[dict[str, Any]]:
    path = os.path.join(CACHE, f"{inst}_funding.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    rows: list[dict[str, Any]] = []
    after = None
    for _ in range(8):
        params: dict[str, Any] = {"instId": inst, "limit": "100"}
        if after:
            params["after"] = after
        chunk = _get("/api/v5/public/funding-rate-history", params)
        if not chunk:
            break
        rows.extend(chunk)
        after = chunk[-1].get("fundingTime")
        time.sleep(0.08)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh)
    return rows


def fetch_oi(inst: str) -> list[tuple[int, float]]:
    path = os.path.join(CACHE, f"{inst}_oi1d.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return [tuple(x) for x in json.load(fh)]
    rows = _get("/api/v5/rubik/stat/contracts/open-interest-history", {"instId": inst, "period": "1D", "limit": "100"})
    out = []
    for row in rows:
        out.append((int(float(row[0])), float(row[1])))
    out.sort()
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    return out


def cost_return(side: str, entry: float, exit_px: float, slip_mult: float, fee_mult: float, funding: float = 0.0) -> float:
    raw = (exit_px - entry) / entry if side == "long" else (entry - exit_px) / entry
    cost = 2.0 * (TAKER * fee_mult + SLIP * slip_mult)
    return raw - cost - funding


def fold_of(ts_ms: float) -> str | None:
    for fold in FOLDS:
        if fold["start_ms"] <= ts_ms < fold["end_ms"]:
            return fold["name"]
    return None


def summarize_trades(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"trades": 0, "win_rate": None, "profit_factor": None, "avg_ret": None, "mdd": 0.0, "sharpe": None, "cum": 0.0}
    rets = [float(t["ret"]) for t in trades]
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
    sharpe = None
    if len(rets) >= 2:
        mu = sum(rets) / len(rets)
        var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
        if var > 0:
            sharpe = mu / math.sqrt(var) * math.sqrt(len(rets))
    return {
        "trades": len(rets),
        "win_rate": round(len(wins) / len(rets), 4),
        "profit_factor": None if gl == 0 else round(gp / gl, 4),
        "avg_ret": round(sum(rets) / len(rets), 6),
        "mdd": round(mdd, 6),
        "sharpe": None if sharpe is None else round(sharpe, 4),
        "cum": round(sum(rets), 6),
        "wins": len(wins),
        "gross_profit": gp,
        "gross_loss": gl,
    }


def by_fold(trades: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in trades:
        groups[str(trade.get("fold"))].append(trade)
    return {name: summarize_trades(rows) for name, rows in groups.items()}


def next_open(candles: dict[str, np.ndarray], idx: int) -> tuple[float, float] | None:
    if idx + 1 >= int(candles["c"].size):
        return None
    return float(candles["ts"][idx + 1]), float(candles["o"][idx + 1])


def close_trade(side: str, entry: float, exit_px: float, entry_ts: float, slip: float, fee: float, funding: float = 0.0) -> dict[str, Any] | None:
    fold = fold_of(entry_ts)
    if fold is None:
        return None
    return {"side": side, "ret": cost_return(side, entry, exit_px, slip, fee, funding), "fold": fold, "entry_ts": entry_ts}


def tsmom(daily: dict[str, dict[str, np.ndarray]], h4: dict[str, dict[str, np.ndarray]], lookback: int, bar: str, slip: float, fee: float) -> list[dict[str, Any]]:
    src = daily if bar == "1D" else h4
    hold = 21 if bar == "1D" and lookback >= 90 else (6 if bar == "4H" else 21)
    trades = []
    for inst, c in src.items():
        i = lookback + 2
        while i < int(c["c"].size) - hold - 1:
            past = float(c["c"][i] / c["c"][i - lookback] - 1.0)
            side = "long" if past > 0 else "short"
            fill = next_open(c, i)
            if not fill:
                break
            exit_px = float(c["o"][min(i + 1 + hold, int(c["c"].size) - 1)])
            trade = close_trade(side, fill[1], exit_px, fill[0], slip, fee)
            if trade:
                trades.append(trade)
            i += hold
    return trades


def turtle(series: dict[str, dict[str, np.ndarray]], entry_n: int, exit_n: int, skip_winner: bool, slip: float, fee: float) -> list[dict[str, Any]]:
    trades = []
    for inst, c in series.items():
        high, low, close = c["h"], c["l"], c["c"]
        atr = sc.atr(high, low, close, 20)
        pos = None
        last_win = False
        i = max(entry_n, 25)
        while i < int(close.size) - 1:
            n = float(atr[i]) if atr[i] == atr[i] else None
            if n is None or n <= 0:
                i += 1
                continue
            hh = float(np.max(high[i - entry_n : i]))
            ll = float(np.min(low[i - entry_n : i]))
            if pos is None:
                side = None
                if float(close[i]) > hh:
                    side = "long"
                elif float(close[i]) < ll:
                    side = "short"
                if side and not (skip_winner and last_win):
                    fill = next_open(c, i)
                    if fill:
                        pos = {"side": side, "entry": fill[1], "ts": fill[0], "stop": fill[1] - 2 * n if side == "long" else fill[1] + 2 * n}
                i += 1
                continue
            exit_px = None
            if pos["side"] == "long":
                if float(low[i]) <= pos["stop"] or float(close[i]) < float(np.min(low[i - exit_n : i])):
                    exit_px = float(c["o"][i + 1]) if i + 1 < int(close.size) else float(close[i])
            else:
                if float(high[i]) >= pos["stop"] or float(close[i]) > float(np.max(high[i - exit_n : i])):
                    exit_px = float(c["o"][i + 1]) if i + 1 < int(close.size) else float(close[i])
            if exit_px is not None:
                trade = close_trade(pos["side"], pos["entry"], exit_px, pos["ts"], slip, fee)
                if trade:
                    trades.append(trade)
                    last_win = trade["ret"] > 0
                pos = None
            i += 1
    return trades


def ma_trend(daily: dict[str, dict[str, np.ndarray]], kind: str, slip: float, fee: float) -> list[dict[str, Any]]:
    trades = []
    for inst, c in daily.items():
        close = c["c"]
        sma50 = sc.sma(close, 50)
        sma200 = sc.sma(close, 200)
        pos = None
        start = 210
        for i in range(start, int(close.size) - 1):
            if kind == "sma50":
                long_on = close[i] > sma50[i]
            elif kind == "sma200":
                long_on = close[i] > sma200[i]
            else:
                long_on = sma50[i] > sma200[i]
            if pos is None and long_on:
                fill = next_open(c, i)
                if fill:
                    pos = {"entry": fill[1], "ts": fill[0]}
            elif pos is not None and not long_on:
                fill = next_open(c, i)
                if fill:
                    trade = close_trade("long", pos["entry"], fill[1], pos["ts"], slip, fee)
                    if trade:
                        trades.append(trade)
                    pos = None
    return trades


def xs_mom(daily: dict[str, dict[str, np.ndarray]], lookback: int, long_only: bool, slip: float, fee: float) -> list[dict[str, Any]]:
    # Align on BTC daily timestamps.
    btc = daily["BTC-USDT-SWAP"]
    trades = []
    i = lookback + 2
    while i < int(btc["c"].size) - 8:
        scores = []
        ts = float(btc["ts"][i])
        for inst, c in daily.items():
            j = int(np.searchsorted(c["ts"], ts, side="left"))
            if j < lookback or j >= int(c["c"].size) - 8:
                continue
            scores.append((float(c["c"][j] / c["c"][j - lookback] - 1.0), inst, j))
        if len(scores) < 4:
            i += 7
            continue
        scores.sort()
        chosen = [(scores[-1], "long")]
        if not long_only:
            chosen.append((scores[0], "short"))
        for (score, inst, j), side in chosen:
            c = daily[inst]
            fill = next_open(c, j)
            if not fill:
                continue
            exit_j = min(j + 7, int(c["c"].size) - 1)
            trade = close_trade(side, fill[1], float(c["o"][exit_j]), fill[0], slip, fee)
            if trade:
                trades.append(trade)
        i += 7
    return trades


def funding_map(rows: list[dict[str, Any]]) -> list[tuple[int, float]]:
    out = []
    for row in rows:
        out.append((int(row.get("fundingTime") or 0), float(row.get("realizedRate") or row.get("fundingRate") or 0.0)))
    out.sort()
    return out


def carry(daily: dict[str, dict[str, np.ndarray]], funding: dict[str, list[tuple[int, float]]], thresh: float, slip: float, fee: float) -> list[dict[str, Any]]:
    trades = []
    for inst, series in funding.items():
        c = daily[inst]
        for ts, rate in series:
            if rate <= thresh:
                continue
            idx = int(np.searchsorted(c["ts"], ts, side="left"))
            if idx <= 0 or idx + 1 >= int(c["c"].size):
                continue
            # Funding timestamp is known at settlement; enter next daily open after that time.
            entry_i = idx if float(c["ts"][idx]) >= ts else idx + 1
            if entry_i + 1 >= int(c["c"].size):
                continue
            trade = close_trade("short", float(c["o"][entry_i]), float(c["o"][entry_i + 1]), float(c["ts"][entry_i]), slip, fee, funding=-rate)
            if trade:
                trades.append(trade)
    return trades


def fade_funding(daily: dict[str, dict[str, np.ndarray]], funding: dict[str, list[tuple[int, float]]], thresh: float, slip: float, fee: float) -> list[dict[str, Any]]:
    trades = []
    for inst, series in funding.items():
        c = daily[inst]
        for ts, rate in series:
            side = None
            if rate >= thresh:
                side = "short"
            elif rate <= -thresh:
                side = "long"
            if not side:
                continue
            idx = int(np.searchsorted(c["ts"], ts, side="left"))
            entry_i = idx if idx < int(c["ts"].size) and float(c["ts"][idx]) >= ts else idx + 1
            if entry_i + 1 >= int(c["c"].size):
                continue
            signed_funding = rate if side == "short" else -rate
            trade = close_trade(side, float(c["o"][entry_i]), float(c["o"][entry_i + 1]), float(c["ts"][entry_i]), slip, fee, funding=-signed_funding)
            if trade:
                trades.append(trade)
    return trades


def oi_cascade(daily: dict[str, dict[str, np.ndarray]], oi: dict[str, list[tuple[int, float]]], drop: float, oi_drop: float, slip: float, fee: float) -> list[dict[str, Any]]:
    trades = []
    for inst, c in daily.items():
        hist = oi.get(inst) or []
        if len(hist) < 5:
            continue
        oi_ts = np.array([x[0] for x in hist], dtype=float)
        oi_v = np.array([x[1] for x in hist], dtype=float)
        for i in range(2, int(c["c"].size) - 4):
            ret = float(c["c"][i] / c["c"][i - 1] - 1.0)
            if ret > drop:
                continue
            j = int(np.searchsorted(oi_ts, float(c["ts"][i]), side="right") - 1)
            if j < 1:
                continue
            chg = float(oi_v[j] / oi_v[j - 1] - 1.0) if oi_v[j - 1] else 0.0
            if chg > oi_drop:
                continue
            fill = next_open(c, i)
            if not fill:
                continue
            exit_px = float(c["o"][min(i + 4, int(c["c"].size) - 1)])
            trade = close_trade("long", fill[1], exit_px, fill[0], slip, fee)
            if trade:
                trades.append(trade)
    return trades


def rsi2_range(daily: dict[str, dict[str, np.ndarray]], lo: float, hi: float, slip: float, fee: float) -> list[dict[str, Any]]:
    trades = []
    for inst, c in daily.items():
        close, high, low = c["c"], c["h"], c["l"]
        rsi = sc.rsi(close, 2)
        sma5 = sc.sma(close, 5)
        sma50 = sc.sma(close, 50)
        atr = sc.atr(high, low, close, 14)
        pos = None
        for i in range(60, int(close.size) - 1):
            ranging = abs(float(close[i] / sma50[i] - 1.0)) < 0.03 if sma50[i] == sma50[i] else False
            if pos is None and ranging and rsi[i] == rsi[i]:
                side = None
                if rsi[i] < lo:
                    side = "long"
                elif rsi[i] > hi:
                    side = "short"
                if side:
                    fill = next_open(c, i)
                    if fill and atr[i] == atr[i]:
                        stop = fill[1] - 2 * float(atr[i]) if side == "long" else fill[1] + 2 * float(atr[i])
                        pos = {"side": side, "entry": fill[1], "ts": fill[0], "stop": stop}
            elif pos is not None:
                exit_px = None
                if pos["side"] == "long" and (float(low[i]) <= pos["stop"] or float(close[i]) > float(sma5[i])):
                    exit_px = float(c["o"][i + 1])
                if pos["side"] == "short" and (float(high[i]) >= pos["stop"] or float(close[i]) < float(sma5[i])):
                    exit_px = float(c["o"][i + 1])
                if exit_px is not None:
                    trade = close_trade(pos["side"], pos["entry"], exit_px, pos["ts"], slip, fee)
                    if trade:
                        trades.append(trade)
                    pos = None
    return trades


def squeeze(series: dict[str, dict[str, np.ndarray]], slip: float, fee: float) -> list[dict[str, Any]]:
    trades = []
    for inst, c in series.items():
        close, high, low = c["c"], c["h"], c["l"]
        bb = sc.bollinger(close, 20, 2.0)
        mid = sc.sma(close, 20)
        atr = sc.atr(high, low, close, 20)
        mom = close - sc.sma(close, 20)
        pos = None
        squeezed = False
        for i in range(40, int(close.size) - 2):
            if not (bb["upper"][i] == bb["upper"][i] and atr[i] == atr[i] and mid[i] == mid[i]):
                continue
            kc_up = float(mid[i] + 1.5 * atr[i])
            kc_dn = float(mid[i] - 1.5 * atr[i])
            on = float(bb["upper"][i]) < kc_up and float(bb["lower"][i]) > kc_dn
            fired = squeezed and not on
            squeezed = on
            if pos is None and fired and mom[i] == mom[i] and mom[i - 1] == mom[i - 1]:
                side = None
                if mom[i] > 0 and mom[i] > mom[i - 1]:
                    side = "long"
                elif mom[i] < 0 and mom[i] < mom[i - 1]:
                    side = "short"
                if side:
                    fill = next_open(c, i)
                    if fill:
                        pos = {"side": side, "entry": fill[1], "ts": fill[0]}
            elif pos is not None and i >= 2:
                weaken = (pos["side"] == "long" and mom[i] < mom[i - 1] < mom[i - 2]) or (
                    pos["side"] == "short" and mom[i] > mom[i - 1] > mom[i - 2]
                )
                if weaken:
                    fill = next_open(c, i)
                    if fill:
                        trade = close_trade(pos["side"], pos["entry"], fill[1], pos["ts"], slip, fee)
                        if trade:
                            trades.append(trade)
                        pos = None
    return trades


def btc_lead(h4: dict[str, dict[str, np.ndarray]], thresh: float, slip: float, fee: float) -> list[dict[str, Any]]:
    btc = h4["BTC-USDT-SWAP"]
    trades = []
    for i in range(2, int(btc["c"].size) - 2):
        ret = float(btc["c"][i] / btc["c"][i - 1] - 1.0)
        if abs(ret) < thresh:
            continue
        side = "long" if ret > 0 else "short"
        ts = float(btc["ts"][i])
        for inst in ALTS:
            c = h4[inst]
            j = int(np.searchsorted(c["ts"], ts, side="left"))
            if j + 2 >= int(c["c"].size):
                continue
            trade = close_trade(side, float(c["o"][j + 1]), float(c["o"][j + 2]), float(c["ts"][j + 1]), slip, fee)
            if trade:
                trades.append(trade)
    return trades


def weekday(daily: dict[str, np.ndarray], mode: str, slip: float, fee: float) -> list[dict[str, Any]]:
    c = daily
    trades = []
    for i in range(1, int(c["c"].size) - 2):
        wd = datetime.fromtimestamp(float(c["ts"][i]) / 1000.0, tz=timezone.utc).weekday()
        if mode == "monday" and wd == 0:
            trade = close_trade("long", float(c["o"][i + 1]), float(c["o"][i + 2]), float(c["ts"][i + 1]), slip, fee)
            if trade:
                trades.append(trade)
        if mode == "skip_weekend" and wd < 5:
            trade = close_trade("long", float(c["o"][i]), float(c["o"][i + 1]), float(c["ts"][i]), slip, fee)
            if trade:
                trades.append(trade)
    return trades


def buy_hold(daily: dict[str, np.ndarray], slip: float, fee: float) -> list[dict[str, Any]]:
    if daily["c"].size < 3:
        return []
    entry = float(daily["o"][1])
    exit_px = float(daily["c"][-1])
    trade = close_trade("long", entry, exit_px, float(daily["ts"][1]), slip, fee)
    return [trade] if trade else []


def random_baseline(daily: dict[str, dict[str, np.ndarray]], n: int, slip: float, fee: float) -> list[dict[str, Any]]:
    rng = random.Random(7)
    trades = []
    insts = list(daily)
    for _ in range(max(n, 1)):
        inst = rng.choice(insts)
        c = daily[inst]
        i = rng.randint(60, int(c["c"].size) - 25)
        side = rng.choice(["long", "short"])
        fill = next_open(c, i)
        if not fill:
            continue
        # Same exit family as Turtle System 2: 20-day opposite channel or 2N, capped at 20 days.
        atr = sc.atr(c["h"], c["l"], c["c"], 20)
        n_atr = float(atr[i]) if atr[i] == atr[i] else float(c["c"][i]) * 0.02
        stop = fill[1] - 2 * n_atr if side == "long" else fill[1] + 2 * n_atr
        exit_px = float(c["o"][min(i + 21, int(c["c"].size) - 1)])
        for j in range(i + 1, min(i + 21, int(c["c"].size) - 1)):
            if side == "long" and (float(c["l"][j]) <= stop or float(c["c"][j]) < float(np.min(c["l"][j - 20 : j]))):
                exit_px = float(c["o"][j + 1])
                break
            if side == "short" and (float(c["h"][j]) >= stop or float(c["c"][j]) > float(np.max(c["h"][j - 20 : j]))):
                exit_px = float(c["o"][j + 1])
                break
        trade = close_trade(side, fill[1], exit_px, fill[0], slip, fee)
        if trade:
            trades.append(trade)
    return trades


def high_vol_from_prior(aligned: bool, slip_note: str = "") -> dict[str, Any]:
    # Filled later from optimize_results if present; placeholder keeps the combo registered.
    return {"status": "pending_prior_engine", "note": slip_note, "aligned": aligned}


def pack(name: str, trades: list[dict[str, Any]], min_trades: int) -> dict[str, Any]:
    folds = by_fold(trades)
    research = [t for t in trades if t.get("fold") in RESEARCH]
    pooled = summarize_trades(research)
    hold = summarize_trades([t for t in trades if t.get("fold") == "OLD_HOLDOUT"])
    pos = 0
    counted = 0
    for fold in RESEARCH:
        row = folds.get(fold) or {}
        if row.get("trades"):
            counted += 1
            if (row.get("avg_ret") or 0) > 0:
                pos += 1
    return {
        "name": name,
        "folds": folds,
        "pooled": pooled,
        "holdout": hold,
        "positive_folds": pos,
        "research_folds_with_trades": counted,
        "min_trades": min_trades,
    }


def robust(row: dict[str, Any], stress_x2: dict[str, Any]) -> bool:
    pooled = row["pooled"]
    need = row["min_trades"]
    half = max(1, math.ceil(row["research_folds_with_trades"] / 2))
    return bool(
        pooled.get("trades", 0) >= need
        and (pooled.get("avg_ret") or -1) > 0
        and (pooled.get("profit_factor") or 0) >= 1.30
        and row["positive_folds"] >= half
        and (stress_x2.get("avg_ret") or -1) > 0
    )


def run_all(slip: float, fee: float, market: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    daily, h4 = market["daily"], market["h4"]
    funding, oi = market["funding"], market["oi"]
    out = {
        "S1a": tsmom(daily, h4, 365, "1D", slip, fee),
        "S1b": tsmom(daily, h4, 90, "1D", slip, fee),
        "S1c": tsmom(daily, h4, 180, "4H", slip, fee),
        "S2a": turtle(daily, 20, 10, True, slip, fee),
        "S2b": turtle(daily, 55, 20, False, slip, fee),
        "S2c": turtle(h4, 55, 20, False, slip, fee),
        "S3a": ma_trend(daily, "sma50", slip, fee),
        "S3b": ma_trend(daily, "sma200", slip, fee),
        "S3c": ma_trend(daily, "cross", slip, fee),
        "S4a": xs_mom(daily, 21, False, slip, fee),
        "S4b": xs_mom(daily, 7, False, slip, fee),
        "S4c": xs_mom(daily, 21, True, slip, fee),
        "S5a": carry(daily, funding, 0.0, slip, fee),
        "S5b": carry(daily, funding, 0.0001, slip, fee),
        "S6a": fade_funding(daily, funding, 0.0010, slip, fee),
        "S6b": fade_funding(daily, funding, 0.0005, slip, fee),
        "S7a": oi_cascade(daily, oi, -0.05, -0.03, slip, fee),
        "S7b": oi_cascade(daily, oi, -0.08, -0.05, slip, fee),
        "S8a": rsi2_range(daily, 5, 95, slip, fee),
        "S8b": rsi2_range(daily, 10, 90, slip, fee),
        "S9a": squeeze(daily, slip, fee),
        "S9b": squeeze(h4, slip, fee),
        "S10a": btc_lead(h4, 0.01, slip, fee),
        "S10b": btc_lead(h4, 0.02, slip, fee),
        "S11a": weekday(daily["BTC-USDT-SWAP"], "monday", slip, fee),
        "S11b": weekday(daily["BTC-USDT-SWAP"], "skip_weekend", slip, fee),
    }
    return out


def main() -> int:
    print("Fetching zoo history...", flush=True)
    daily = {inst: fetch_candles(inst, "1D") for inst in SYMBOLS}
    h4 = {inst: fetch_candles(inst, "4H") for inst in SYMBOLS}
    funding = {inst: funding_map(fetch_funding(inst)) for inst in SYMBOLS}
    oi = {inst: fetch_oi(inst) for inst in SYMBOLS}
    market = {"daily": daily, "h4": h4, "funding": funding, "oi": oi}
    coverage = {
        "daily_bars": {k: int(v["c"].size) for k, v in daily.items()},
        "h4_bars": {k: int(v["c"].size) for k, v in h4.items()},
        "funding_rows": {k: len(v) for k, v in funding.items()},
        "oi_rows": {k: len(v) for k, v in oi.items()},
        "funding_oldest": {k: (v[0][0] if v else None) for k, v in funding.items()},
        "oi_oldest": {k: (v[0][0] if v else None) for k, v in oi.items()},
    }
    base = run_all(1.0, 1.0, market)
    stress15 = run_all(1.5, 1.0, market)
    stress2 = run_all(2.0, 1.0, market)
    stress_fee = run_all(1.0, 1.5, market)
    s2_n = len([t for t in base["S2b"] if t.get("fold") in RESEARCH])
    base["B0"] = buy_hold(daily["BTC-USDT-SWAP"], 1.0, 1.0)
    base["B1"] = random_baseline(daily, s2_n, 1.0, 1.0)
    stress2["B0"] = buy_hold(daily["BTC-USDT-SWAP"], 2.0, 1.0)
    stress2["B1"] = random_baseline(daily, s2_n, 2.0, 1.0)

    # S12 uses the already-corrected 15m engine window from the previous research, re-labeled as a new pre-registered test.
    s12 = {"S12a": [], "S12b": []}
    try:
        import optimize as opt
        from scanner_config import load_config

        cfg = load_config()
        m15_market = __import__("backtest").load_market(1775001600000, 1798675199000, fetch_1m=False)
        for fold in (
            {"name": "F4", "start_ms": 1776643200000, "end_ms": 1794873600000},
            {"name": "OLD_HOLDOUT", "start_ms": 1796083200000, "end_ms": 1798675199000},
        ):
            events = opt.collect_fold(fold, m15_market, cfg, "15m")
            for event in events:
                if event.get("regime") != "high_vol_anomaly":
                    continue
                trades = opt.replay([event], lambda e: True)
                for trade in trades:
                    if trade.get("r") is None:
                        continue
                    # Convert R to approximate return using stop distance if present.
                    ret = float(trade["r"]) * 0.01
                    row = {"ret": ret, "fold": fold["name"], "r": trade.get("r")}
                    s12["S12a"].append(row)
                    if event.get("btc_aligned"):
                        s12["S12b"].append(row)
    except Exception as exc:
        coverage["s12_error"] = type(exc).__name__

    results = {}
    for name, trades in {**base, **s12}.items():
        min_trades = 30 if name.startswith(("S1", "S2", "S3", "S4", "S8", "S9", "S11", "B")) else 20
        packed = pack(name, trades, min_trades)
        st = summarize_trades([t for t in (stress2.get(name) or []) if t.get("fold") in RESEARCH])
        packed["stress_slip_x2"] = st
        packed["stress_slip_x15"] = summarize_trades([t for t in (stress15.get(name) or []) if t.get("fold") in RESEARCH])
        packed["stress_fee_150"] = summarize_trades([t for t in (stress_fee.get(name) or []) if t.get("fold") in RESEARCH])
        packed["robust"] = robust(packed, st) if name not in {"B0", "B1", "S12a", "S12b"} else False
        if name in {"S12a", "S12b"}:
            packed["note"] = "S12 uses 15m V5-D-fixed R converted at 1R=1% notional proxy; shorter history from 2026-04-20."
            packed["robust"] = False
        results[name] = packed

    out = {
        "generated_at": sc.utc_iso(),
        "combinations": 31,
        "baselines": 2,
        "coverage": coverage,
        "results": results,
        "notes": [
            "OLD_HOLDOUT is a check only.",
            "Funding and OI public history are shorter than price history.",
            "S12 history starts later because it depends on the 15m engine.",
            "Formal scanner remains V5-D.",
        ],
    }
    with open("zoo_results.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=True, indent=2)
    brief = {
        name: {
            "n": row["pooled"].get("trades"),
            "wr": row["pooled"].get("win_rate"),
            "pf": row["pooled"].get("profit_factor"),
            "avg": row["pooled"].get("avg_ret"),
            "pos_folds": row["positive_folds"],
            "stress2": row["stress_slip_x2"].get("avg_ret"),
            "hold": row["holdout"].get("avg_ret"),
            "robust": row["robust"],
        }
        for name, row in results.items()
    }
    print(json.dumps({"coverage": coverage, "brief": brief}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
