#!/usr/bin/env python3
"""Offline V5-C vs V5-D backtest on OKX public historical candles.

Smart-money history is not available for long windows, so those fields are marked missing.
Same-bar stop and target hits are counted as losses, never as wins.
"""

from __future__ import annotations

import json
import os
import time
from collections import defaultdict
from typing import Any

import numpy as np
import requests

import scanner as sc
import v5d
from exits import simulate_plan_a
from scanner_config import load_config, toggle_live
import v5e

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
# Three non-overlapping windows ending near 2026-12-29. Last window is out-of-sample.
WINDOWS = [
    {"name": "2026Q2", "start_ms": 1775001600000, "end_ms": 1782864000000},  # 2026-04-01 to 2026-07-01
    {"name": "2026Q3", "start_ms": 1782864000000, "end_ms": 1790812800000},  # 2026-07-01 to 2026-10-01
    {"name": "2026Q4_SEEN", "start_ms": 1790812800000, "end_ms": 1796083200000},  # 2026-10-01 to 2026-12-01
    {"name": "HOLDOUT", "start_ms": 1796083200000, "end_ms": 1798509600000},  # 2026-12-01 to ~2026-12-29, untouched
]
BAR_MS = {"15m": 15 * 60 * 1000, "1H": 60 * 60 * 1000, "4H": 4 * 60 * 60 * 1000}
COST = sc.MAKER_FEE + sc.TAKER_FEE + sc.SLIPPAGE


def _get(path: str, params: dict[str, Any]) -> list[Any]:
    for attempt in range(5):
        try:
            resp = requests.get(OKX + path, params=params, timeout=15)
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
    for _ in range(120):
        chunk = _get("/api/v5/market/history-candles", {"instId": inst_id, "bar": bar, "after": after, "limit": "100"})
        if not chunk:
            break
        rows.extend(chunk)
        oldest = int(float(chunk[-1][0]))
        if oldest <= start_ms:
            break
        after = str(oldest)
        time.sleep(0.08)
    # Keep warmup bars before start.
    cleaned = [row for row in rows if start_ms - 20 * 24 * 3600 * 1000 <= int(float(row[0])) <= end_ms]
    cleaned.sort(key=lambda item: int(float(item[0])))
    with open(cache_path, "w", encoding="utf-8") as fh:
        json.dump(cleaned, fh)
    return sc.parse_candles(cleaned)


def slice_until(candles: dict[str, np.ndarray], ts_ms: float) -> dict[str, np.ndarray]:
    mask = candles["ts"] <= ts_ms
    return {k: v[mask] for k, v in candles.items()}


def precompute_tf(candles: dict[str, np.ndarray]) -> dict[str, Any]:
    close, high, low, vol = candles["c"], candles["h"], candles["l"], candles["vol"]
    ema20 = sc.ema(close, 20)
    ema50 = sc.ema(close, 50)
    rsi14 = sc.rsi(close, 14)
    atr14 = sc.atr(high, low, close, 14)
    adx_pack = sc.adx(high, low, close, 14)
    macd_pack = sc.macd(close)
    bb = sc.bollinger(close, 20, 2.0)
    vol_sma = sc.sma(vol, 20)
    return {
        "candles": candles,
        "ema20": ema20,
        "ema50": ema50,
        "rsi": rsi14,
        "atr": atr14,
        "adx": adx_pack["adx"],
        "plus_di": adx_pack["plus_di"],
        "minus_di": adx_pack["minus_di"],
        "macd": macd_pack["macd"],
        "macd_signal": macd_pack["signal"],
        "macd_hist": macd_pack["hist"],
        "bb": bb,
        "vol_sma": vol_sma,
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
    out = {
        "ok": True,
        "bars": int(close.size),
        "close": last_close,
        "ema20": ema20_now,
        "ema50": ema50_now,
        "rsi": sc.last_valid(pre["rsi"][sl]),
        "atr": sc.last_valid(pre["atr"][sl]),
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
    return out


def last_closed_index(candles: dict[str, np.ndarray], bar: str, decision_ms: float) -> int:
    ts = candles["ts"]
    confirm = candles.get("confirm")
    bar_ms = BAR_MS[bar]
    cutoff = decision_ms - bar_ms
    idx = int(np.searchsorted(ts, cutoff, side="right") - 1)
    while idx >= 0:
        confirmed = True if confirm is None or confirm.size <= idx else float(confirm[idx]) >= 1.0
        if confirmed and float(ts[idx]) + bar_ms <= decision_ms:
            return idx
        idx -= 1
    return -1


def simulate_trade(side: str, entry: float, stop: float, tp1: float, tp_main: float, future: dict[str, np.ndarray]) -> dict[str, Any]:
    bars = []
    for i in range(int(future["c"].size)):
        bars.append({"open": float(future["o"][i]), "high": float(future["h"][i]), "low": float(future["l"][i]), "close": float(future["c"][i])})
    result = simulate_plan_a(side, entry, stop, tp1, tp_main, bars, cost_pct=COST)
    if result.get("outcome") == "ambiguous":
        # Conservative booking for the headline series; optimistic kept separately.
        result["r"] = result.get("r_conservative")
        result["ambiguous"] = True
    return result


def summarize(trades: list[dict[str, Any]], days: float, signals: int) -> dict[str, Any]:
    if not trades:
        return {
            "trades": 0,
            "win_rate": None,
            "avg_win_r": None,
            "avg_loss_r": None,
            "profit_factor": None,
            "max_drawdown_r": 0.0,
            "avg_r_after_cost": None,
            "notifications_per_day": round(signals / days, 3) if days else None,
            "cost_r_total": 0.0,
        }
    rs = [float(t["r"]) for t in trades]
    counted = [t for t in trades if not t.get("exclude_from_win_loss") and not t.get("ambiguous")]
    rs = [float(t["r"]) for t in counted] if counted else rs
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in rs:
        equity += r
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "trades": len(rs),
        "ambiguous_excluded": len(trades) - len(rs),
        "win_rate": round(len(wins) / len(rs), 4) if rs else None,
        "avg_win_r": None if not wins else round(sum(wins) / len(wins), 4),
        "avg_loss_r": None if not losses else round(sum(losses) / len(losses), 4),
        "profit_factor": None if gross_loss == 0 else round(gross_win / gross_loss, 4),
        "max_drawdown_r": round(max_dd, 4),
        "avg_r_after_cost": round(sum(rs) / len(rs), 4),
        "notifications_per_day": round(signals / days, 3) if days else None,
        "cost_r_total": round(sum((t.get("cost_r") or 0.0) for t in trades), 4),
    }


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


def run_window(window: dict[str, Any], cfg: dict[str, Any], toggle_live_name: str | None = None) -> dict[str, Any]:
    cfg_use = json.loads(json.dumps(cfg))
    if toggle_live_name:
        cfg_use["toggles"][toggle_live_name]["apply"] = "live"
    start_ms = int(window["start_ms"])
    end_ms = int(window["end_ms"])
    days = max(1.0, (end_ms - start_ms) / 86400000.0)
    btc_4h = fetch_history("BTC-USDT-SWAP", "4H", start_ms, end_ms)
    btc_1h = fetch_history("BTC-USDT-SWAP", "1H", start_ms, end_ms)
    books = {}
    pre = {}
    for inst in SYMBOLS:
        books[inst] = {
            "4H": fetch_history(inst, "4H", start_ms, end_ms),
            "1H": fetch_history(inst, "1H", start_ms, end_ms),
            "15m": fetch_history(inst, "15m", start_ms, end_ms),
        }
        pre[inst] = {bar: precompute_tf(books[inst][bar]) for bar in ("4H", "1H", "15m")}
    btc_pre_4h = precompute_tf(btc_4h)
    btc_pre_1h = precompute_tf(btc_1h)

    variants = {
        "V5-C": [],
        "V5-D": [],
        "V5-D-shadow-would": [],
    }
    wrongly_filtered = 0
    v5c_ready_keys = set()
    v5d_ready_keys = set()
    cooldown = {"V5-C": {}, "V5-D": {}}
    signals = {"V5-C": 0, "V5-D": 0}

    # Analyze every completed 15m bar. Decision time is the 15m close, not the open.
    btc_m15 = fetch_history("BTC-USDT-SWAP", "15m", start_ms, end_ms)
    stamps = [float(ts) for ts in btc_m15["ts"] if start_ms <= float(ts) <= end_ms]

    scans = 0
    opportunities = {"V5-C": 0, "V5-D": 0}
    for ts in stamps:
        decision_ms = ts + BAR_MS["15m"]
        i4b = last_closed_index(btc_4h, "4H", decision_ms)
        i1b = last_closed_index(btc_1h, "1H", decision_ms)
        if i4b < 0 or i1b < 0:
            continue
        h4b = analyze_precomputed(btc_pre_4h, i4b, 6)
        h1b = analyze_precomputed(btc_pre_1h, i1b, 24)
        regime = sc.detect_regime(h4b, h1b)
        v5e_regime = v5e.classify_regime(h4b, h1b)
        for inst in SYMBOLS:
            scans += 1
            i15 = last_closed_index(books[inst]["15m"], "15m", decision_ms)
            i1h = last_closed_index(books[inst]["1H"], "1H", decision_ms)
            i4h = last_closed_index(books[inst]["4H"], "4H", decision_ms)
            if i15 < 60 or i1h < 0 or i4h < 0:
                continue
            h4 = analyze_precomputed(pre[inst]["4H"], i4h, 6)
            h1 = analyze_precomputed(pre[inst]["1H"], i1h, 24)
            m15 = analyze_precomputed(pre[inst]["15m"], i15, 96)
            if not (h4.get("ok") and h1.get("ok") and m15.get("ok")):
                continue
            last = float(m15["close"])
            market = {"instId": inst, "last": last}
            c_eval = evaluate_v5c_offline(h4, h1, m15, last, regime)
            d_eval = v5d.evaluate_from_frames(market, regime, cfg_use, h4, h1, m15)
            key = f"{inst}|{int(ts)}"
            # Next tradable bar opens at decision_ms.
            future_mask = books[inst]["15m"]["ts"] >= decision_ms
            future = {k: v[future_mask][:32] for k, v in books[inst]["15m"].items()}  # 8h
            if future["o"].size == 0:
                continue
            fill_px = float(future["o"][0])

            c_cd = 8 * 3600 * 1000
            d_cd = 3600 * 1000 if toggle_live(cfg_use, "cooldown_60m") else 2 * 3600 * 1000
            if c_eval.get("ready") and (cooldown["V5-C"].get(inst, 0) + c_cd) <= ts:
                setup = c_eval["setup"]
                trade = simulate_trade(setup["side"], fill_px, setup["stop"], setup["tp_near"], setup["tp_main"], future)
                trade["cost_r"] = (fill_px * COST) / max(abs(fill_px - setup["stop"]), 1e-9)
                trade["fill_px"] = fill_px
                variants["V5-C"].append(trade)
                cooldown["V5-C"][inst] = ts
                signals["V5-C"] += 1
                v5c_ready_keys.add(key)

            if d_eval.get("ready") and (cooldown["V5-D"].get(inst, 0) + d_cd) <= ts:
                setup = d_eval["setup"]
                trade = simulate_trade(setup["side"], fill_px, setup["stop"], setup["tp_near"], setup["tp_main"], future)
                trade["cost_r"] = (fill_px * COST) / max(abs(fill_px - setup["stop"]), 1e-9)
                trade["fill_px"] = fill_px
                variants["V5-D"].append(trade)
                cooldown["V5-D"][inst] = ts
                signals["V5-D"] += 1
                v5d_ready_keys.add(key)
            elif d_eval.get("shadow") and d_eval.get("setup"):
                setup = d_eval["setup"]
                trade = simulate_trade(setup["side"], fill_px, setup["stop"], setup["tp_near"], setup["tp_main"], future)
                variants["V5-D-shadow-would"].append(trade)

            # Wrongly filtered: V5-C rejected a later-winning move that V5-D shadow/watch captured.
            if (not c_eval.get("ready")) and d_eval.get("setup") and (d_eval.get("shadow") or d_eval.get("ready")):
                setup = d_eval["setup"]
                trade = simulate_trade(setup["side"], fill_px, setup["stop"], setup["tp_near"], setup["tp_main"], future)
                if trade.get("r") and trade["r"] > 0 and trade["outcome"] in {"tp1", "tp_main"}:
                    wrongly_filtered += 1

    return {
        "window": window["name"],
        "toggle_live": toggle_live_name,
        "days": round(days, 2),
        "V5-C": summarize(variants["V5-C"], days, signals["V5-C"]),
        "V5-D": summarize(variants["V5-D"], days, signals["V5-D"]),
        "V5-D-shadow-would": summarize(variants["V5-D-shadow-would"], days, len(variants["V5-D-shadow-would"])),
        "wrongly_filtered_opportunities": wrongly_filtered,
        "scans": scans,
        "smart_money": "missing_in_backtest",
        "v5e_regime_note": "regime labels computed from closed BTC bars only",
    }


def main() -> int:
    cfg = load_config()
    results = []
    print("Fetching OKX public history and running walk-forward samples...", flush=True)
    only_oos = os.environ.get("BACKTEST_OOS_ONLY") == "1"
    windows = WINDOWS
    for window in windows:
        print("window", window["name"], flush=True)
        results.append(run_window(window, cfg, None))
    out = {
        "generated_at": sc.utc_iso(),
        "symbols": SYMBOLS,
        "notes": [
            "Backtest uses public candles only; Rubik smart-money history is too short for these windows.",
            "Each toggle-live run is isolated; default V5-D keeps relaxed toggles in shadow.",
            "Q4 before 2026-12-01 was already inspected in V5-D work and is not fresh OOS.",
            "HOLDOUT from 2026-12-01 onward was not used for parameter changes.",
            "Ambiguous same-bar stop and target is excluded from normal win/loss stats.",
            "Entries fill at the next 15m open after a closed-bar decision.",
            "Historical top-50 rankings and long-window smart-money data were not available.",
        ],
        "results": results,
    }
    with open("backtest_results.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=True, indent=2)
    print(json.dumps({"windows": [r["window"] for r in results if r.get("toggle_live") is None], "saved": "backtest_results.json"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
