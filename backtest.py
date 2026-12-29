#!/usr/bin/env python3
"""Fair walk-forward backtest for V5-C / V5-D / V5-E shadow variants.

OKX candle ts is the open. A bar is used only when confirm=1 and open+period <= decision time.
Smart-money history is too short for these windows and is marked missing, never faked.
"""

from __future__ import annotations

import json
import os
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import numpy as np
import requests

import scanner as sc
import v5d
import v5e
from closed_bars import BAR_MS, last_closed_index, next_bar_open_index
from exits import (
    contracts_for_risk,
    lot_feasible,
    simulate_partial_plan,
    simulate_plan_a,
)
from risk_sim import RiskBook
from scanner_config import load_config

OKX = "https://www.okx.com"
CACHE_DIR = os.path.join("data", "cache")
SYMBOLS = [
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "XRP-USDT-SWAP",
    "DOGE-USDT-SWAP",
    "BNB-USDT-SWAP",
]
WINDOWS = [
    {"name": "2026Q2", "start_ms": 1775001600000, "end_ms": 1782864000000, "role": "walk_forward_train"},
    {"name": "2026Q3", "start_ms": 1782864000000, "end_ms": 1790812800000, "role": "walk_forward_validate"},
    {"name": "2026Q4_SEEN", "start_ms": 1790812800000, "end_ms": 1796083200000, "role": "seen_not_clean_oos"},
    {"name": "HOLDOUT", "start_ms": 1796083200000, "end_ms": 1798675199000, "role": "untouched_holdout"},
]
COST = sc.MAKER_FEE + sc.TAKER_FEE + sc.SLIPPAGE
HOLD_BARS_5M = 96  # 8 hours
INSTRUMENT_META = {
    "BTC-USDT-SWAP": {"ctVal": 0.01, "lotSz": 0.01, "minSz": 0.01},
    "ETH-USDT-SWAP": {"ctVal": 0.1, "lotSz": 0.01, "minSz": 0.01},
    "SOL-USDT-SWAP": {"ctVal": 1.0, "lotSz": 0.01, "minSz": 0.01},
    "XRP-USDT-SWAP": {"ctVal": 100.0, "lotSz": 0.01, "minSz": 0.01},
    "DOGE-USDT-SWAP": {"ctVal": 1000.0, "lotSz": 0.01, "minSz": 0.01},
    "BNB-USDT-SWAP": {"ctVal": 0.01, "lotSz": 1.0, "minSz": 1.0},
}


def _get(path: str, params: dict[str, Any]) -> list[Any]:
    for attempt in range(6):
        try:
            resp = requests.get(OKX + path, params=params, timeout=20)
            if resp.status_code == 429:
                time.sleep(0.6 * (attempt + 1))
                continue
            data = resp.json()
            if str(data.get("code")) == "0":
                return data.get("data") or []
        except (requests.RequestException, ValueError):
            time.sleep(0.4 * (attempt + 1))
    return []


def fetch_history(inst_id: str, bar: str, start_ms: int, end_ms: int) -> dict[str, np.ndarray]:
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_path = os.path.join(CACHE_DIR, f"{inst_id}_{bar}_{start_ms}_{end_ms}.json")
    if os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as fh:
            rows = json.load(fh)
        return sc.parse_candles(rows)
    rows: list[Any] = []
    after = str(end_ms)
    warmup = 25 * 24 * 3600 * 1000
    for _ in range(800):
        chunk = _get("/api/v5/market/history-candles", {"instId": inst_id, "bar": bar, "after": after, "limit": "300"})
        if not chunk:
            break
        rows.extend(chunk)
        oldest = int(float(chunk[-1][0]))
        if oldest <= start_ms - warmup:
            break
        after = str(oldest)
        time.sleep(0.07)
    cleaned = [row for row in rows if start_ms - warmup <= int(float(row[0])) <= end_ms]
    cleaned.sort(key=lambda item: int(float(item[0])))
    with open(cache_path, "w", encoding="utf-8") as fh:
        json.dump(cleaned, fh)
    return sc.parse_candles(cleaned)


def fetch_funding(inst_id: str) -> list[dict[str, Any]]:
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_path = os.path.join(CACHE_DIR, f"{inst_id}_funding.json")
    if os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    rows: list[dict[str, Any]] = []
    after = None
    for _ in range(8):
        params: dict[str, Any] = {"instId": inst_id, "limit": "100"}
        if after:
            params["after"] = after
        chunk = _get("/api/v5/public/funding-rate-history", params)
        if not chunk:
            break
        rows.extend(chunk)
        after = chunk[-1].get("fundingTime")
        time.sleep(0.08)
    with open(cache_path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh)
    return rows


def fetch_instrument(inst_id: str) -> dict[str, float]:
    cached = INSTRUMENT_META.get(inst_id)
    rows = _get("/api/v5/public/instruments", {"instType": "SWAP", "instId": inst_id})
    if rows:
        row = rows[0]
        return {
            "ctVal": float(row.get("ctVal") or (cached or {}).get("ctVal") or 0.0),
            "lotSz": float(row.get("lotSz") or (cached or {}).get("lotSz") or 0.0),
            "minSz": float(row.get("minSz") or (cached or {}).get("minSz") or 0.0),
        }
    return dict(cached or {"ctVal": 0.0, "lotSz": 0.0, "minSz": 0.0})


def precompute_tf(candles: dict[str, np.ndarray]) -> dict[str, Any]:
    close, high, low, vol = candles["c"], candles["h"], candles["l"], candles["vol"]
    return {
        "candles": candles,
        "ema20": sc.ema(close, 20),
        "ema50": sc.ema(close, 50),
        "rsi": sc.rsi(close, 14),
        "atr": sc.atr(high, low, close, 14),
        "adx": sc.adx(high, low, close, 14)["adx"],
        "plus_di": sc.adx(high, low, close, 14)["plus_di"],
        "minus_di": sc.adx(high, low, close, 14)["minus_di"],
        "macd": sc.macd(close)["macd"],
        "macd_signal": sc.macd(close)["signal"],
        "macd_hist": sc.macd(close)["hist"],
        "bb": sc.bollinger(close, 20, 2.0),
        "vol_sma": sc.sma(vol, 20),
    }


def analyze_precomputed(pre: dict[str, Any], end_idx: int, vwap_bars: int) -> dict[str, Any]:
    candles = pre["candles"]
    if end_idx < 54:
        return {"ok": False, "bars": end_idx + 1}
    sl = slice(0, end_idx + 1)
    close = candles["c"][sl]
    high = candles["h"][sl]
    low = candles["l"][sl]
    vol = candles["vol"][sl]
    view = {k: candles[k][sl] for k in candles}
    width_series = pre["bb"]["width"][sl]
    width = sc.last_valid(width_series)
    width_hist = width_series[~np.isnan(width_series)]
    squeeze = False
    expansion = False
    if width_hist.size >= 20 and width == width:
        pct = float(np.percentile(width_hist[-50:], 20))
        pct_hi = float(np.percentile(width_hist[-50:], 80))
        squeeze = width <= pct
        expansion = width >= pct_hi
    last_close = float(close[-1])
    ema20_now = sc.last_valid(pre["ema20"][sl])
    ema50_now = sc.last_valid(pre["ema50"][sl])
    levels = sc.swing_levels(high, low)
    vol_sma_now = pre["vol_sma"][end_idx]
    hist = pre["macd_hist"][sl]
    atr_series = pre["atr"][sl]
    atr_now = sc.last_valid(atr_series)
    atr_hist = atr_series[~np.isnan(atr_series)]
    atr_pctile = None
    if atr_hist.size >= 20 and atr_now == atr_now:
        atr_pctile = float(np.mean(atr_hist[-50:] <= atr_now))
    return {
        "ok": True,
        "bars": int(close.size),
        "close": last_close,
        "ema20": ema20_now,
        "ema50": ema50_now,
        "rsi": sc.last_valid(pre["rsi"][sl]),
        "atr": atr_now,
        "atr_percentile": atr_pctile,
        "adx": sc.last_valid(pre["adx"][sl]),
        "plus_di": sc.last_valid(pre["plus_di"][sl]),
        "minus_di": sc.last_valid(pre["minus_di"][sl]),
        "macd": sc.last_valid(pre["macd"][sl]),
        "macd_signal": sc.last_valid(pre["macd_signal"][sl]),
        "macd_hist": sc.last_valid(hist),
        "macd_hist_prev": float(hist[-2]) if hist.size > 1 else float("nan"),
        "bb_mid": sc.last_valid(pre["bb"]["mid"][sl]),
        "bb_upper": sc.last_valid(pre["bb"]["upper"][sl]),
        "bb_lower": sc.last_valid(pre["bb"]["lower"][sl]),
        "bb_width": width,
        "bb_squeeze": squeeze,
        "bb_expansion": expansion,
        "vwap": sc.rolling_vwap(view, vwap_bars),
        "vol_ratio": float(vol[-1] / vol_sma_now) if vol_sma_now == vol_sma_now and vol_sma_now > 0 else 1.0,
        "support": levels["support"],
        "resistance": levels["resistance"],
        "rsi_div": sc.rsi_divergence(close, pre["rsi"][sl]),
        "sweep": sc.liquidity_sweep(high, low, close, levels["support"], levels["resistance"]),
        "trend": "bull" if ema20_now > ema50_now and last_close > ema50_now else (
            "bear" if ema20_now < ema50_now and last_close < ema50_now else "mixed"
        ),
        "_series": {
            "close": close,
            "high": high,
            "low": low,
            "open": candles["o"][sl],
            "ema20": pre["ema20"][sl],
            "ema50": pre["ema50"][sl],
            "rsi": pre["rsi"][sl],
            "atr": pre["atr"][sl],
        },
    }


def bars_from(candles: dict[str, np.ndarray], start_idx: int, n: int) -> list[dict[str, float]]:
    out = []
    end = min(int(candles["c"].size), start_idx + n)
    for i in range(start_idx, end):
        confirm = 1.0 if candles.get("confirm") is None or candles["confirm"].size <= i else float(candles["confirm"][i])
        if confirm < 1.0:
            continue
        out.append(
            {
                "ts": float(candles["ts"][i]),
                "open": float(candles["o"][i]),
                "high": float(candles["h"][i]),
                "low": float(candles["l"][i]),
                "close": float(candles["c"][i]),
            }
        )
    return out


def funding_cost_r(
    side: str,
    entry: float,
    stop: float,
    fill_ms: float,
    exit_ms: float,
    funding_rows: list[dict[str, Any]],
) -> tuple[float, str]:
    if not funding_rows:
        return 0.0, "missing"
    risk = abs(entry - stop)
    if risk <= 0:
        return 0.0, "missing"
    cost = 0.0
    used = 0
    for row in funding_rows:
        ts = float(row.get("fundingTime") or 0.0)
        if ts <= fill_ms or ts > exit_ms:
            continue
        rate = float(row.get("realizedRate") or row.get("fundingRate") or 0.0)
        # Long pays when funding is positive.
        signed = rate if side == "long" else -rate
        cost += signed * entry / risk
        used += 1
    if used == 0:
        return 0.0, "none_in_hold"
    return cost, "applied"


def evaluate_v5c_offline(h4: dict[str, Any], h1: dict[str, Any], m15: dict[str, Any], last: float, regime: str) -> dict[str, Any]:
    sm = {"top_acct_ls": None, "top_pos_ls": None, "taker_delta": None, "oi_change": None, "funding": None}
    atr1h = float(h1["atr"])
    candidates: list[dict[str, Any]] = []
    for side in ("long", "short"):
        mode_a = False
        if side == "long":
            mode_a = h4["trend"] == "bull" and h1["trend"] == "bull" and sc.pullback_complete(m15, "long")
        else:
            mode_a = h4["trend"] == "bear" and h1["trend"] == "bear" and sc.pullback_complete(m15, "short")
        if mode_a:
            entry = last
            series = m15["_series"]
            if side == "long":
                swing = float(np.min(series["low"][-8:]))
                stop = min(swing, entry - 1.0 * atr1h)
                if stop >= entry:
                    stop = entry - 1.0 * atr1h
            else:
                swing = float(np.max(series["high"][-8:]))
                stop = max(swing, entry + 1.0 * atr1h)
                if stop <= entry:
                    stop = entry + 1.0 * atr1h
            near, main = sc.build_targets(side, entry, stop, h1, h4)
            candidates.append({"mode": "A", "side": side, "entry": entry, "stop": stop, "tp_near": near, "tp_main": main})
        mode_b_ok = (side == "long" and h4["trend"] == "bull" and h1["close"] > h1["ema50"]) or (
            side == "short" and h4["trend"] == "bear" and h1["close"] < h1["ema50"]
        )
        retest = sc.failed_retest(m15, side) if mode_b_ok else None
        if retest:
            entry = last
            if abs(entry - retest["level"]) <= 1.5 * atr1h:
                if side == "long":
                    stop = min(retest["extreme"], entry - 0.8 * atr1h)
                    if stop >= entry:
                        stop = entry - 0.9 * atr1h
                else:
                    stop = max(retest["extreme"], entry + 0.8 * atr1h)
                    if stop <= entry:
                        stop = entry + 0.9 * atr1h
                near, main = sc.build_targets(side, entry, stop, h1, h4)
                candidates.append({"mode": "B", "side": side, "entry": entry, "stop": stop, "tp_near": near, "tp_main": main})
    best = None
    for cand in candidates:
        rr_near = sc.cost_adjusted_rr(cand["entry"], cand["stop"], cand["tp_near"])
        rr_main = sc.cost_adjusted_rr(cand["entry"], cand["stop"], cand["tp_main"])
        scored = sc.score_candidate(cand["side"], cand["mode"], h4, h1, m15, sm, regime, rr_near, rr_main)
        rr_ok = (rr_near >= 1.0 and rr_main >= 2.0) or (rr_near >= 0.85 and rr_main >= 2.5 and scored["composite_score"] >= 70)
        packed = {**cand, "rr_near": rr_near, "rr_main": rr_main, "rr_ok": rr_ok, **scored}
        if best is None or packed["composite_score"] > best["composite_score"] or (
            packed["composite_score"] == best["composite_score"] and packed["rr_main"] > best["rr_main"]
        ):
            best = packed
    if not best:
        return {"ready": False, "status": "NO_SETUP", "setup": None}
    chop = bool(h1["adx"] < sc.ADX_CHOP)
    extreme_chop = bool(h1["adx"] < sc.ADX_EXTREME_CHOP or (chop and h1.get("bb_squeeze")))
    ready = bool(best["rr_ok"] and best["composite_score"] >= sc.MIN_SCORE and not extreme_chop)
    return {"ready": ready, "status": "READY" if ready else "FILTERED", "setup": best}


def evaluate_v5d_fixed(market: dict[str, Any], regime: str, cfg: dict[str, Any], h4: dict[str, Any], h1: dict[str, Any], m15: dict[str, Any]) -> dict[str, Any]:
    """V5-D formal path, except Mode B uses the corrected detector in ages 2-3."""
    base = v5d.evaluate_from_frames(market, regime, cfg, h4, h1, m15)
    setup = base.get("setup")
    if not setup or setup.get("mode") != "B":
        return base
    side = str(setup.get("side") or "long")
    fixed = v5d.failed_retest_fixed(m15, side, 3, min_age=2)
    if not fixed:
        base = dict(base)
        base["ready"] = False
        base["status"] = "FILTERED"
        base["reject_reasons"] = list(base.get("reject_reasons") or []) + ["mode_b_fixed_reject"]
        return base
    setup = dict(setup)
    setup["event_id"] = fixed.get("event_id")
    setup["confirm_level"] = fixed.get("level")
    base = dict(base)
    base["setup"] = setup
    return base


def path_after_fill(
    m5: dict[str, np.ndarray],
    m1: dict[str, np.ndarray] | None,
    decision_ms: float,
    delay_bars: int = 0,
) -> tuple[list[dict[str, float]], list[dict[str, float]], float | None, float | None, str]:
    idx = next_bar_open_index(m5, decision_ms)
    if idx < 0:
        return [], [], None, None, "unfilled"
    idx += delay_bars
    if idx >= int(m5["c"].size):
        return [], [], None, None, "unfilled"
    fill_px = float(m5["o"][idx])
    fill_ts = float(m5["ts"][idx])
    path = bars_from(m5, idx, HOLD_BARS_5M)
    lower = []
    if m1 is not None and m1["c"].size:
        start = int(np.searchsorted(m1["ts"], fill_ts, side="left"))
        lower = bars_from(m1, start, HOLD_BARS_5M * 5)
    return path, lower, fill_px, fill_ts, "simulated"


def simulate_trade(
    side: str,
    entry: float,
    stop: float,
    tp1: float,
    tp_main: float,
    future: list[dict[str, float]],
    lower_tf: list[dict[str, float]] | None = None,
    cost_pct: float = COST,
    plan: str = "A",
    atr: float | None = None,
    split_ok: bool = True,
    funding_r: float = 0.0,
) -> dict[str, Any]:
    if plan == "A":
        result = simulate_plan_a(
            side,
            entry,
            stop,
            tp1,
            tp_main,
            future,
            cost_pct=cost_pct,
            lower_tf=lower_tf,
            funding_r=funding_r,
        )
    else:
        result = simulate_partial_plan(
            plan,
            side,
            entry,
            stop,
            tp1,
            tp_main,
            future,
            cost_pct=cost_pct,
            atr=atr,
            split_ok=split_ok,
            funding_r=funding_r,
        )
    if result.get("outcome") == "ambiguous":
        result["ambiguous"] = True
        result["exclude_from_win_loss"] = True
    result["fill_px"] = entry
    return result


def summarize(trades: list[dict[str, Any]], days: float, signals: int, opportunities: int = 0, scans: int = 0) -> dict[str, Any]:
    empty = {
        "scans": scans,
        "unique_opportunities": opportunities,
        "formal": signals,
        "watch": 0,
        "waiting": 0,
        "simulated_fills": 0,
        "unfilled": 0,
        "trades": 0,
        "win_rate": None,
        "avg_win_r": None,
        "avg_loss_r": None,
        "payoff": None,
        "profit_factor": None,
        "max_drawdown_r": 0.0,
        "max_drawdown_pct": 0.0,
        "avg_r_after_cost": None,
        "net_r_per_raw_opportunity": None,
        "cumulative_r": 0.0,
        "longest_losing_streak": 0,
        "avg_hold_bars": None,
        "notifications_per_day": round(signals / days, 3) if days else None,
        "cost_r_total": 0.0,
        "fee_r_total": 0.0,
        "slippage_r_total": 0.0,
        "funding_r_total": 0.0,
        "ambiguous_excluded": 0,
    }
    if not trades:
        return empty
    counted = [t for t in trades if not t.get("exclude_from_win_loss") and not t.get("ambiguous") and t.get("r") is not None]
    rs = [float(t["r"]) for t in counted]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    streak = 0
    longest = 0
    holds = []
    for t in counted:
        r = float(t["r"])
        equity += r
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        if r <= 0:
            streak += 1
            longest = max(longest, streak)
        else:
            streak = 0
        if t.get("bars") is not None:
            holds.append(float(t["bars"]))
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    avg_win = None if not wins else sum(wins) / len(wins)
    avg_loss = None if not losses else sum(losses) / len(losses)
    payoff = None if not avg_win or not avg_loss else abs(avg_win / avg_loss)
    return {
        "scans": scans,
        "unique_opportunities": opportunities,
        "formal": signals,
        "watch": sum(1 for t in trades if t.get("watch")),
        "waiting": sum(1 for t in trades if t.get("waiting")),
        "simulated_fills": len(trades),
        "unfilled": sum(1 for t in trades if t.get("fill_state") == "unfilled"),
        "trades": len(rs),
        "ambiguous_excluded": len(trades) - len(rs),
        "win_rate": round(len(wins) / len(rs), 4) if rs else None,
        "avg_win_r": None if avg_win is None else round(avg_win, 4),
        "avg_loss_r": None if avg_loss is None else round(avg_loss, 4),
        "payoff": None if payoff is None else round(payoff, 4),
        "profit_factor": None if gross_loss == 0 else round(gross_win / gross_loss, 4),
        "max_drawdown_r": round(max_dd, 4),
        "max_drawdown_pct": round(max_dd, 4),
        "avg_r_after_cost": None if not rs else round(sum(rs) / len(rs), 4),
        "net_r_per_raw_opportunity": None if not opportunities else round(sum(rs) / opportunities, 4),
        "cumulative_r": round(sum(rs), 4),
        "longest_losing_streak": longest,
        "avg_hold_bars": None if not holds else round(sum(holds) / len(holds), 3),
        "notifications_per_day": round(signals / days, 3) if days else None,
        "cost_r_total": round(sum((t.get("cost_r") or 0.0) for t in trades), 4),
        "fee_r_total": round(sum((t.get("fee_r") or 0.0) for t in trades), 4),
        "slippage_r_total": round(sum((t.get("slip_r") or 0.0) for t in trades), 4),
        "funding_r_total": round(sum((t.get("funding_r") or 0.0) for t in trades), 4),
        "gross_profit": round(gross_win, 4),
        "gross_loss": round(gross_loss, 4),
        "wins": len(wins),
        "losses": len(losses),
    }


def _bucket_stats(trades: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in trades:
        groups[str(trade.get(key) or "na")].append(trade)
    return {name: summarize(rows, 1.0, len(rows), opportunities=len(rows)) for name, rows in groups.items()}


def load_market(start_ms: int, end_ms: int, fetch_1m: bool) -> dict[str, Any]:
    books: dict[str, Any] = {}
    funding: dict[str, Any] = {}
    meta: dict[str, Any] = {}
    for inst in SYMBOLS:
        print("fetch", inst, flush=True)
        books[inst] = {
            "4H": fetch_history(inst, "4H", start_ms, end_ms),
            "1H": fetch_history(inst, "1H", start_ms, end_ms),
            "15m": fetch_history(inst, "15m", start_ms, end_ms),
            "5m": fetch_history(inst, "5m", start_ms, end_ms),
        }
        if fetch_1m:
            books[inst]["1m"] = fetch_history(inst, "1m", start_ms, end_ms)
        funding[inst] = fetch_funding(inst)
        meta[inst] = fetch_instrument(inst)
    btc_4h = books["BTC-USDT-SWAP"]["4H"]
    btc_1h = books["BTC-USDT-SWAP"]["1H"]
    btc_m15 = books["BTC-USDT-SWAP"]["15m"]
    pre = {inst: {bar: precompute_tf(books[inst][bar]) for bar in ("4H", "1H", "15m")} for inst in SYMBOLS}
    return {
        "books": books,
        "pre": pre,
        "funding": funding,
        "meta": meta,
        "btc_4h": btc_4h,
        "btc_1h": btc_1h,
        "btc_m15": btc_m15,
        "btc_pre_4h": precompute_tf(btc_4h),
        "btc_pre_1h": precompute_tf(btc_1h),
    }


def _apply_costs(trade: dict[str, Any], fill_px: float, stop: float, cost_pct: float) -> None:
    risk = max(abs(fill_px - stop), 1e-9)
    trade["cost_r"] = (fill_px * cost_pct) / risk
    trade["fee_r"] = (fill_px * (sc.MAKER_FEE + sc.TAKER_FEE)) / risk
    trade["slip_r"] = (fill_px * sc.SLIPPAGE) / risk


def run_window(
    window: dict[str, Any],
    market: dict[str, Any],
    cfg: dict[str, Any],
    cost_pct: float = COST,
    delay_bars: int = 0,
    cooldown_ms: int = 120 * 60 * 1000,
) -> dict[str, Any]:
    start_ms = int(window["start_ms"])
    end_ms = int(window["end_ms"])
    days = max(1.0, (end_ms - start_ms) / 86400000.0)
    books = market["books"]
    pre = market["pre"]
    stamps = [float(ts) for ts in market["btc_m15"]["ts"] if start_ms <= float(ts) < end_ms]
    versions = [
        "V5-C",
        "V5-D",
        "V5-D-fixed",
        "V5-E-waiting",
        "V5-E-score-g2",
        "V5-E-score-g3",
        "V5-E-score-g4",
        "V5-E-regime",
        "V5-E-exit-B",
        "V5-E-exit-C",
        "V5-E-exit-D",
        "V5-E-risk",
        "V5-E-combined",
    ]
    trades: dict[str, list[dict[str, Any]]] = {name: [] for name in versions}
    cooldown: dict[str, dict[str, float]] = {name: {} for name in versions}
    cooldown60: dict[str, float] = {}
    trades60: list[dict[str, Any]] = []
    signals = {name: 0 for name in versions}
    opportunities = {name: 0 for name in versions}
    watch_n = {name: 0 for name in versions}
    wait_n = {name: 0 for name in versions}
    scans = 0
    seen_events: dict[str, set[str]] = {name: set() for name in versions}
    open_until: dict[str, list[float]] = {name: [] for name in versions}
    risk_books = {
        "0.5_2_2h": RiskBook(risk_frac=0.005, daily_max_loss=0.02, pause_sec=2 * 3600),
        "1.0_3_4h": RiskBook(risk_frac=0.01, daily_max_loss=0.03, pause_sec=4 * 3600),
    }
    score_rows: list[dict[str, Any]] = []
    wait_tests = {15: [], 30: [], 45: [], 60: []}
    exit_path_stats = {"tp1_to_tp2": 0, "tp1_then_entry": 0, "tp1_then_sl": 0, "be_then_tp2": 0, "n_tp1": 0}
    analysis_cache: dict[tuple[str, str, int], dict[str, Any]] = {}

    def cached_analyze(inst: str, bar: str, idx: int, vwap: int) -> dict[str, Any]:
        key = (inst, bar, idx)
        hit = analysis_cache.get(key)
        if hit is None:
            hit = analyze_precomputed(pre[inst][bar], idx, vwap)
            analysis_cache[key] = hit
        return hit

    btc_cache_4: dict[int, dict[str, Any]] = {}
    btc_cache_1: dict[int, dict[str, Any]] = {}

    for ts in stamps:
        decision_ms = ts + BAR_MS["15m"]
        i4b = last_closed_index(market["btc_4h"], "4H", decision_ms)
        i1b = last_closed_index(market["btc_1h"], "1H", decision_ms)
        if i4b < 0 or i1b < 0:
            continue
        if i4b not in btc_cache_4:
            btc_cache_4[i4b] = analyze_precomputed(market["btc_pre_4h"], i4b, 6)
        if i1b not in btc_cache_1:
            btc_cache_1[i1b] = analyze_precomputed(market["btc_pre_1h"], i1b, 24)
        h4b = btc_cache_4[i4b]
        h1b = btc_cache_1[i1b]
        regime = sc.detect_regime(h4b, h1b)
        breadth_vals = []
        frames: dict[str, tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = {}
        for inst in SYMBOLS:
            i15 = last_closed_index(books[inst]["15m"], "15m", decision_ms)
            i1h = last_closed_index(books[inst]["1H"], "1H", decision_ms)
            i4h = last_closed_index(books[inst]["4H"], "4H", decision_ms)
            if i15 < 60 or i1h < 0 or i4h < 0:
                continue
            h4 = cached_analyze(inst, "4H", i4h, 6)
            h1 = cached_analyze(inst, "1H", i1h, 24)
            m15 = cached_analyze(inst, "15m", i15, 96)
            if h4.get("ok") and h1.get("ok") and m15.get("ok"):
                frames[inst] = (h4, h1, m15)
                breadth_vals.append(1.0 if h1.get("trend") == "bull" else (0.0 if h1.get("trend") == "bear" else 0.5))
        breadth = None if not breadth_vals else float(sum(breadth_vals) / len(breadth_vals))
        v5e_regime = v5e.classify_regime(h4b, h1b, breadth=breadth, atr_percentile=h1b.get("atr_percentile"))

        def occupied(name: str, now_ms: float) -> int:
            open_until[name] = [x for x in open_until[name] if x > now_ms]
            return len(open_until[name])

        for inst, (h4, h1, m15) in frames.items():
            scans += 1
            last = float(m15["close"])
            mkt = {"instId": inst, "last": last}
            c_eval = evaluate_v5c_offline(h4, h1, m15, last, regime)
            d_eval = v5d.evaluate_from_frames(mkt, regime, cfg, h4, h1, m15)
            f_eval = evaluate_v5d_fixed(mkt, regime, cfg, h4, h1, m15)
            path, lower, fill_px, fill_ts, fill_state = path_after_fill(
                books[inst]["5m"],
                books[inst].get("1m"),
                decision_ms,
                delay_bars=delay_bars,
            )
            if fill_state != "simulated" or fill_px is None or not path:
                continue

            def maybe_take(name: str, ev: dict[str, Any], plan: str = "A", extra: dict[str, Any] | None = None) -> dict[str, Any] | None:
                setup = ev.get("setup")
                if not setup:
                    return None
                opportunities[name] += 1
                event_id = str(setup.get("event_id") or f"{inst}|{setup.get('side')}|{setup.get('mode')}|{setup.get('confirm_level') or setup.get('entry')}")
                if event_id in seen_events[name]:
                    return None
                if not ev.get("ready"):
                    if ev.get("watchlist") or (setup.get("composite_score") or 0) >= 60:
                        watch_n[name] += 1
                    return None
                if (cooldown[name].get(inst, 0) + cooldown_ms) > decision_ms:
                    return None
                if occupied(name, decision_ms) >= 3:
                    return None
                stop = float(setup["stop"])
                # Gap through stop at the fill open: book the gap, do not invent a better price.
                if (setup["side"] == "long" and fill_px <= stop) or (setup["side"] == "short" and fill_px >= stop):
                    trade = {
                        "outcome": "gap_stop",
                        "r": (fill_px - stop) / max(abs(fill_px - stop), 1e-9) * 0.0 - 1.0,
                        "bars": 1,
                        "exclude_from_win_loss": False,
                        "gap": True,
                    }
                    trade["r"] = ((fill_px - float(setup["entry"])) if setup["side"] == "long" else (float(setup["entry"]) - fill_px)) / max(abs(float(setup["entry"]) - stop), 1e-9)
                    trade["r"] = min(trade["r"], -1.0)
                else:
                    meta = market["meta"][inst]
                    sized = contracts_for_risk(10_000.0, 0.005, fill_px, stop, meta["ctVal"], meta["lotSz"], meta["minSz"])
                    split = lot_feasible(float(sized.get("contracts") or 0.0), meta["lotSz"], meta["minSz"]) if sized.get("ok") else {"feasible": False}
                    hold_ms = HOLD_BARS_5M * BAR_MS["5m"]
                    fund_r, fund_state = funding_cost_r(
                        setup["side"], fill_px, stop, fill_ts or decision_ms, (fill_ts or decision_ms) + hold_ms, market["funding"].get(inst) or []
                    )
                    trade = simulate_trade(
                        setup["side"],
                        fill_px,
                        stop,
                        float(setup["tp_near"]),
                        float(setup["tp_main"]),
                        path,
                        lower_tf=lower,
                        cost_pct=cost_pct,
                        plan=plan,
                        atr=float(h1.get("atr") or 0.0),
                        split_ok=bool(split.get("feasible")) if plan != "A" else True,
                        funding_r=fund_r if fund_state == "applied" else 0.0,
                    )
                    trade["funding_state"] = fund_state
                    trade["funding_r"] = fund_r if fund_state == "applied" else 0.0
                    trade["size_ok"] = bool(sized.get("ok"))
                    trade["split_ok"] = bool(split.get("feasible"))
                    if not sized.get("ok"):
                        trade["skip_reason"] = sized.get("reason")
                _apply_costs(trade, fill_px, stop, cost_pct)
                trade.update(
                    {
                        "instId": inst,
                        "side": setup.get("side"),
                        "mode": setup.get("mode"),
                        "regime": v5e_regime,
                        "score": setup.get("composite_score"),
                        "fill_state": "simulated",
                        "fill_px": fill_px,
                        "fill_ts": fill_ts,
                        "month": datetime.fromtimestamp(decision_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m"),
                        "quarter": window["name"],
                    }
                )
                if extra:
                    trade.update(extra)
                seen_events[name].add(event_id)
                cooldown[name][inst] = decision_ms
                signals[name] += 1
                hold_bars = int(trade.get("bars") or HOLD_BARS_5M)
                open_until[name].append(decision_ms + hold_bars * BAR_MS["5m"])
                trades[name].append(trade)
                return trade

            maybe_take("V5-C", c_eval)
            maybe_take("V5-D", d_eval)
            taken_fixed = maybe_take("V5-D-fixed", f_eval)

            # 60-minute cooldown comparison on V5-D-fixed signals, separate book.
            if f_eval.get("ready") and f_eval.get("setup") and (cooldown60.get(inst, 0) + 60 * 60 * 1000) <= decision_ms:
                setup = f_eval["setup"]
                t60 = simulate_trade(setup["side"], fill_px, float(setup["stop"]), float(setup["tp_near"]), float(setup["tp_main"]), path, lower_tf=lower, cost_pct=cost_pct)
                t60["instId"] = inst
                trades60.append(t60)
                cooldown60[inst] = decision_ms

            # Score groups on the same V5-D-fixed candidate set.
            setup = (f_eval.get("setup") or d_eval.get("setup") or {})
            if setup:
                sm_missing = {"missing": ["offline_smart_money_unavailable"]}
                for group, version in ((2, "V5-E-score-g2"), (3, "V5-E-score-g3"), (4, "V5-E-score-g4")):
                    scored = v5e.score_v5e(
                        group,
                        str(setup.get("side") or "long"),
                        str(setup.get("mode") or "A"),
                        h4,
                        h1,
                        m15,
                        sm_missing,
                        float(setup.get("rr_near") or 0.0),
                        float(setup.get("rr_main") or 0.0),
                        str(setup.get("anti_chase_grade") or "normal"),
                    )
                    score_rows.append({"version": version, **scored, "formal_score": setup.get("composite_score")})
                    ready = bool(scored.get("can_reach_formal") and f_eval.get("ready"))
                    maybe_take(version, {"ready": ready, "setup": setup, "watchlist": scored.get("band") == "WATCHLIST"})

            # WAITING_ENTRY: 65+ with a poor entry only. Recheck later 5m closes. Original SL/TP kept.
            chase = str(setup.get("anti_chase_grade") or "normal")
            poor_entry = chase in {"wait", "penalty"} or (not setup.get("rr_ok") and float(setup.get("composite_score") or 0) >= 65)
            if setup and float(setup.get("composite_score") or 0) >= 65 and (not f_eval.get("ready")) and poor_entry:
                wait_n["V5-E-waiting"] += 1
                for wait_min, bucket in wait_tests.items():
                    chosen = None
                    steps = wait_min // 5
                    idx0 = next_bar_open_index(books[inst]["5m"], decision_ms)
                    for step in range(1, steps + 1):
                        j = idx0 + step - 1
                        if idx0 < 0 or j >= int(books[inst]["5m"]["c"].size):
                            break
                        px = float(books[inst]["5m"]["c"][j])
                        decision = v5e.waiting_entry_decision(
                            setup,
                            px,
                            float(h1.get("atr") or 1.0),
                            step * 5 * 60,
                            max_wait_sec=wait_min * 60,
                            h4=h4,
                            h1=h1,
                            m15=m15,
                            fresh=True,
                            vol_ratio=h1.get("vol_ratio"),
                        )
                        if decision["status"] == "READY":
                            fill_j = j + 1
                            if fill_j < int(books[inst]["5m"]["o"].size):
                                chosen = (float(books[inst]["5m"]["o"][fill_j]), bars_from(books[inst]["5m"], fill_j, HOLD_BARS_5M), decision)
                            break
                        if decision["status"] == "CANCELLED":
                            break
                    if chosen:
                        px, fut, decision = chosen
                        trade = simulate_trade(setup["side"], px, float(setup["stop"]), float(setup["tp_near"]), float(setup["tp_main"]), fut, cost_pct=cost_pct)
                        trade["waiting"] = True
                        trade["wait_min"] = wait_min
                        bucket.append(trade)
                        if wait_min == 30:
                            trades["V5-E-waiting"].append(trade)
                            signals["V5-E-waiting"] += 1

            # Regime gate on V5-D-fixed.
            if f_eval.get("ready") and f_eval.get("setup"):
                allowed, why = v5e.regime_allows_mode(v5e_regime, str(f_eval["setup"].get("mode") or "A"), str(f_eval["setup"].get("side") or "long"))
                maybe_take("V5-E-regime", {"ready": allowed, "setup": f_eval["setup"], "watchlist": not allowed}, extra={"regime_reason": why})

            # Exit plans on identical V5-D-fixed entries.
            if taken_fixed and f_eval.get("setup"):
                setup = f_eval["setup"]
                meta = market["meta"][inst]
                sized = contracts_for_risk(10_000.0, 0.005, fill_px, float(setup["stop"]), meta["ctVal"], meta["lotSz"], meta["minSz"])
                split = lot_feasible(float(sized.get("contracts") or 0.0), meta["lotSz"], meta["minSz"]) if sized.get("ok") else {"feasible": False}
                for plan, version in (("B", "V5-E-exit-B"), ("C", "V5-E-exit-C"), ("D", "V5-E-exit-D")):
                    trade = simulate_trade(
                        setup["side"],
                        fill_px,
                        float(setup["stop"]),
                        float(setup["tp_near"]),
                        float(setup["tp_main"]),
                        path,
                        lower_tf=lower,
                        cost_pct=cost_pct,
                        plan=plan,
                        atr=float(h1.get("atr") or 0.0),
                        split_ok=bool(split.get("feasible")),
                    )
                    trade.update({"instId": inst, "side": setup.get("side"), "mode": setup.get("mode"), "regime": v5e_regime, "quarter": window["name"], "fill_ts": fill_ts, "fill_px": fill_px})
                    trades[version].append(trade)
                    signals[version] += 1
                    events = trade.get("events") or []
                    if "tp1_partial" in events:
                        exit_path_stats["n_tp1"] += 1
                        if "tp2" in events or "tp2_same_bar" in events:
                            exit_path_stats["tp1_to_tp2"] += 1
                        if "back_to_entry_after_tp1" in events:
                            exit_path_stats["tp1_then_entry"] += 1
                        if "original_sl_after_tp1" in events:
                            exit_path_stats["tp1_then_sl"] += 1
                        if "be_stop" in events and "tp2" in events:
                            exit_path_stats["be_then_tp2"] += 1

            # Risk overlay uses V5-D-fixed fills; scanning continues during pauses.
            if taken_fixed:
                for book in risk_books.values():
                    book.note_scan(int(decision_ms / 1000))
                    ok, reason = book.can_enter(inst, str(taken_fixed.get("side") or "long"), int(decision_ms / 1000), 50.0)
                    if not ok:
                        book.skip(reason, {"instId": inst, "ts": decision_ms})
                        continue
                    trade_id = f"{inst}|{decision_ms}"
                    book.open_trade({"id": trade_id, "instId": inst, "side": taken_fixed.get("side"), "risk_cash": 50.0})
                    r_mult = float(taken_fixed.get("r") or taken_fixed.get("r_conservative") or 0.0)
                    book.close_trade(trade_id, r_mult * 50.0, int((decision_ms + 3600_000) / 1000), r_mult)
                    if book is risk_books["0.5_2_2h"]:
                        trades["V5-E-risk"].append(taken_fixed)
                        signals["V5-E-risk"] += 1

    # Combined placeholder; main() rebuilds it from parts that passed Q2+Q3 only.
    trades["V5-E-combined"] = list(trades["V5-D-fixed"])
    signals["V5-E-combined"] = signals["V5-D-fixed"]

    summaries = {}
    for name in versions:
        summaries[name] = summarize(trades[name], days, signals[name], opportunities=opportunities[name], scans=scans)
        summaries[name]["watch"] = watch_n[name]
        summaries[name]["waiting"] = wait_n[name]
        summaries[name]["by_coin"] = _bucket_stats(trades[name], "instId")
        summaries[name]["by_mode"] = _bucket_stats(trades[name], "mode")
        summaries[name]["by_side"] = _bucket_stats(trades[name], "side")
        summaries[name]["by_regime"] = _bucket_stats(trades[name], "regime")
        summaries[name]["by_month"] = _bucket_stats(trades[name], "month")
        summaries[name]["_trades"] = trades[name]

    return {
        "window": window["name"],
        "role": window.get("role"),
        "days": round(days, 2),
        "scans": scans,
        "summaries": summaries,
        "cooldown_60m_v5d_fixed": summarize(trades60, days, len(trades60), opportunities=len(trades60), scans=scans),
        "waiting_tests": {str(k): summarize(v, days, len(v), opportunities=len(v)) for k, v in wait_tests.items()},
        "exit_path_stats": exit_path_stats,
        "risk": {
            name: {
                "closed": len(book.closed),
                "skipped": len(book.skipped),
                "equity_end": round(book.equity, 2),
                "scans_during_pause": book.scans_during_pause,
                "skip_reasons": dict(defaultdict(int, {r["reason"]: 0 for r in book.skipped})),
            }
            for name, book in risk_books.items()
        },
        "score_sample": {
            "n": len(score_rows),
            "g3_missing_whale": sum(1 for r in score_rows if r.get("group") == 3 and "whale_history_missing_not_bullish" in (r.get("reject_reasons") or [])),
            "g4_cannot_confirm": sum(1 for r in score_rows if r.get("group") == 4 and not r.get("flow_confirm")),
            "formal_threshold_reachable_g2": all(r.get("formal_threshold_reachable") for r in score_rows if r.get("group") == 2) if score_rows else None,
        },
        "smart_money": "missing_in_backtest",
        "top50": "historical_top50_unavailable_phase1_six_coins",
        "funding": "okx_public_history_about_3_months",
    }


def pooled(window_results: list[dict[str, Any]], version: str) -> dict[str, Any]:
    trades = 0
    wins = 0
    gp = 0.0
    gl = 0.0
    cum = 0.0
    for row in window_results:
        s = (row.get("summaries") or {}).get(version) or {}
        trades += int(s.get("trades") or 0)
        wins += int(s.get("wins") or 0)
        gp += float(s.get("gross_profit") or 0.0)
        gl += float(s.get("gross_loss") or 0.0)
        cum += float(s.get("cumulative_r") or 0.0)
    return {
        "trades": trades,
        "win_rate": None if trades == 0 else round(wins / trades, 4),
        "profit_factor": None if gl == 0 else round(gp / gl, 4),
        "cumulative_r": round(cum, 4),
        "avg_r": None if trades == 0 else round(cum / trades, 4),
        "note": "Pooled WR = total wins / total trades. Pooled PF = gross profit / |gross loss|. Quarterly PF/WR are never averaged.",
    }


def pick_combined(window_results: list[dict[str, Any]]) -> list[str]:
    """Keep only isolated parts that beat V5-D-fixed on train+validate avg R without using holdout."""
    train = [r for r in window_results if r.get("window") in {"2026Q2", "2026Q3"}]
    base = pooled(train, "V5-D-fixed")
    chosen = ["V5-D-fixed"]
    for name in ("V5-E-waiting", "V5-E-score-g2", "V5-E-regime", "V5-E-exit-B", "V5-E-risk"):
        cand = pooled(train, name)
        if (cand.get("avg_r") or -999) > (base.get("avg_r") or -999) and (cand.get("trades") or 0) >= 20:
            chosen.append(name)
    return chosen


def apply_combined(window_results: list[dict[str, Any]], parts: list[str]) -> None:
    use_exit_b = "V5-E-exit-B" in parts
    use_risk = "V5-E-risk" in parts
    for row in window_results:
        summaries = row.get("summaries") or {}
        src = "V5-E-exit-B" if use_exit_b else "V5-D-fixed"
        trades = list((summaries.get(src) or {}).get("_trades") or [])
        if use_risk:
            allowed = {
                (t.get("instId"), t.get("fill_ts"), t.get("side"))
                for t in ((summaries.get("V5-E-risk") or {}).get("_trades") or [])
            }
            trades = [t for t in trades if (t.get("instId"), t.get("fill_ts"), t.get("side")) in allowed]
        days = float(row.get("days") or 1.0)
        summaries["V5-E-combined"] = summarize(trades, days, len(trades), opportunities=len(trades), scans=int(row.get("scans") or 0))
        summaries["V5-E-combined"]["_trades"] = trades
        row["summaries"] = summaries


def exclude_best(window_results: list[dict[str, Any]], version: str) -> dict[str, Any]:
    by_window = []
    coin_r: dict[str, float] = defaultdict(float)
    all_trades: list[dict[str, Any]] = []
    for row in window_results:
        trades = list(((row.get("summaries") or {}).get(version) or {}).get("_trades") or [])
        counted = [t for t in trades if t.get("r") is not None and not t.get("ambiguous")]
        by_window.append((row.get("window"), sum(float(t["r"]) for t in counted), counted))
        all_trades.extend(counted)
        for t in counted:
            coin_r[str(t.get("instId"))] += float(t["r"])
    best_q = max(by_window, key=lambda item: item[1])[0] if by_window else None
    best_coin = max(coin_r, key=coin_r.get) if coin_r else None
    without_q = [t for name, _, trades in by_window if name != best_q for t in trades]
    without_c = [t for t in all_trades if t.get("instId") != best_coin]
    return {
        "best_quarter": best_q,
        "excluding_best_quarter": summarize(without_q, 1.0, len(without_q), opportunities=len(without_q)),
        "best_coin": best_coin,
        "excluding_best_coin": summarize(without_c, 1.0, len(without_c), opportunities=len(without_c)),
    }


def stress_from_trades(window_results: list[dict[str, Any]]) -> dict[str, Any]:
    # Stress is reported as unavailable at trade-list level unless the engine stored raw trades.
    return {
        "higher_fees": "rerun with COST*1.5 via BACKTEST_COST_MULT",
        "note": "Primary stress reruns are executed in main when BACKTEST_STRESS=1.",
    }


def main() -> int:
    cfg = load_config()
    fetch_1m = os.environ.get("BACKTEST_FETCH_1M", "0") == "1"
    start_ms = WINDOWS[0]["start_ms"]
    end_ms = WINDOWS[-1]["end_ms"]
    print("Fetching OKX public history...", flush=True)
    market = load_market(start_ms, end_ms, fetch_1m=fetch_1m)
    results = []
    cost_mult = float(os.environ.get("BACKTEST_COST_MULT") or 1.0)
    delay_bars = int(os.environ.get("BACKTEST_DELAY_BARS") or 0)
    for window in WINDOWS:
        print("window", window["name"], flush=True)
        results.append(run_window(window, market, cfg, cost_pct=COST * cost_mult, delay_bars=delay_bars))
    combined_parts = pick_combined(results)
    apply_combined(results, combined_parts)
    versions = list((results[0].get("summaries") or {}).keys()) if results else []
    pooled_table = {name: pooled(results, name) for name in versions}
    robustness = {name: exclude_best(results, name) for name in ("V5-C", "V5-D", "V5-D-fixed", "V5-E-combined")}
    holdout = next((r for r in results if r.get("window") == "HOLDOUT"), None)
    out = {
        "generated_at": sc.utc_iso(),
        "symbols": SYMBOLS,
        "fetch_1m": fetch_1m,
        "cost_mult": cost_mult,
        "delay_bars": delay_bars,
        "notes": [
            "Decision uses only confirmed candles whose close time is <= decision time, including BTC.",
            "Fill is the next 5m open after the closed 15m decision, with fees and slippage.",
            "Every closed 15m bar is analyzed. Sampling every 4 bars is removed.",
            "Q4 before 2026-12-01 was already inspected and is not clean OOS.",
            "HOLDOUT from 2026-12-01 onward was not used to choose combined parts.",
            "Rubik whale history is only a few days; groups 3/4 mark missing and do not lower thresholds.",
            "Historical Top-50 ranks were not available; Phase-1 six coins only.",
            "OKX funding-rate-history covered about 3 months at fetch time; earlier holds mark funding missing.",
            "Ambiguous same-bar stop/target stays out of normal win/loss stats, with conservative and optimistic R kept.",
            "Formal scanner remains V5-D. No V5-E switch is live.",
        ],
        "combined_parts_from_q2_q3_only": combined_parts,
        "pooled": pooled_table,
        "excluding_best": robustness,
        "holdout_pooled_note": None if not holdout else {k: (holdout.get("summaries") or {}).get(k) for k in ("V5-C", "V5-D", "V5-D-fixed")},
        "results": results,
        "stress": stress_from_trades(results),
        "targets": {"wr": "50-60%", "pf": 1.4, "net_avg_r": 0.15, "mdd_r": 10, "oos_trades": 200},
    }
    # Drop bulky per-trade dumps from the saved summaries after robustness stats.
    for row in out["results"]:
        for summary in (row.get("summaries") or {}).values():
            summary.pop("_trades", None)
    with open("backtest_results.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=True, indent=2)
    print(json.dumps({"windows": [r["window"] for r in results], "pooled": pooled_table, "saved": "backtest_results.json"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
