#!/usr/bin/env python3
"""OKX Strategy V5 Top-50 multi-indicator scanner and read-only position watchdog.

Default strategy is V5-D. Set config.json scanner_version to V5-C for the control group.
Zero AI usage in Stage 1. Deterministic indicators only. OKX access is strictly signed GET.
The only HTTP POST is the signed webhook delivery to WEBHOOK_URL.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import numpy as np
import requests

OKX_BASE = "https://www.okx.com"
STATE_PATH = os.path.join("state", "daemon_state.json")
LAST_SCAN_PATH = "last_scan.json"
HTTP_TIMEOUT = 12
MAX_WORKERS = 8
TOP_N = 50
MIN_VOLUME_USD = 5_000_000.0
MAX_SPREAD_BPS = 15.0
COOLDOWN_SEC = 2 * 3600
PENDING_STALE_SEC = 12 * 3600
BTC_SHOCK_PCT = 1.5
MAKER_FEE = 0.0002
TAKER_FEE = 0.0005
SLIPPAGE = 0.0002
R_MILESTONES = (1.0, 1.5, 2.0)
R_ADVERSE = -0.65
MAX_SLOTS = 3
MIN_SCORE = 65.0
ADX_CHOP = 18.0
ADX_EXTREME_CHOP = 15.0

PRIVATE_GET_PATHS = frozenset(
    {
        "/api/v5/account/balance",
        "/api/v5/account/positions",
        "/api/v5/trade/orders-pending",
        "/api/v5/trade/orders-algo-pending",
    }
)

STABLE_BASES = frozenset(
    {"USDC", "USDT", "DAI", "FDUSD", "TUSD", "USDE", "USD1", "PYUSD", "USDG"}
)

_THREAD = threading.local()
_RATE_LOCK = threading.Lock()
_RATE_NEXT = 0.0
_RATE_INTERVAL = 1.0 / 18.0


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def unix_ts() -> int:
    return int(time.time())


def log(msg: str) -> None:
    print(f"[{utc_iso()}] {msg}", flush=True)


def fnum(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def json_safe(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, np.ndarray):
        return [json_safe(v) for v in obj.tolist()]
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


def env_secret(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def session() -> requests.Session:
    sess = getattr(_THREAD, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(
            {
                "User-Agent": "okx-v5c-scanner/1.0",
                "Accept": "application/json",
            }
        )
        _THREAD.session = sess
    return sess


def rate_limit() -> None:
    global _RATE_NEXT
    with _RATE_LOCK:
        now = time.monotonic()
        if now < _RATE_NEXT:
            time.sleep(_RATE_NEXT - now)
            now = time.monotonic()
        _RATE_NEXT = now + _RATE_INTERVAL


def http_get(url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
    last_err = "request failed"
    for attempt in range(5):
        rate_limit()
        try:
            resp = session().get(url, params=params, headers=headers, timeout=HTTP_TIMEOUT)
            if resp.status_code == 429:
                retry_after = fnum(resp.headers.get("Retry-After"), 0.6 * (attempt + 1))
                time.sleep(min(max(retry_after, 0.4), 4.0))
                last_err = "HTTP 429"
                continue
            if resp.status_code >= 500:
                time.sleep(0.4 * (attempt + 1))
                last_err = f"HTTP {resp.status_code}"
                continue
            data = resp.json()
            if not isinstance(data, dict):
                last_err = "non-object JSON"
                time.sleep(0.3 * (attempt + 1))
                continue
            code = str(data.get("code", ""))
            if code not in ("0", ""):
                last_err = f"OKX code {code}"
                if code in {"50011", "50061"}:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                return data
            return data
        except (requests.RequestException, ValueError, json.JSONDecodeError) as exc:
            last_err = type(exc).__name__
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(last_err)


def okx_public(path: str, params: dict[str, Any] | None = None) -> list[Any]:
    payload = http_get(OKX_BASE + path, params=params)
    if str(payload.get("code", "")) != "0":
        raise RuntimeError(f"public {path} failed")
    data = payload.get("data")
    return data if isinstance(data, list) else []


def okx_sign(secret: str, timestamp: str, method: str, request_path: str, body: str = "") -> str:
    message = f"{timestamp}{method.upper()}{request_path}{body}"
    digest = hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def okx_private_get(path: str, params: dict[str, Any] | None = None) -> list[Any]:
    if path not in PRIVATE_GET_PATHS:
        raise RuntimeError("refusing non-whitelisted OKX private path")
    api_key = env_secret("OKX_API_KEY")
    secret = env_secret("OKX_SECRET_KEY")
    passphrase = env_secret("OKX_PASSPHRASE")
    if not api_key or not secret or not passphrase:
        raise RuntimeError("missing OKX read-only credentials")
    query = ""
    if params:
        query = "?" + urlencode([(k, str(v)) for k, v in params.items() if v is not None and v != ""])
    request_path = path + query
    timestamp = utc_now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    headers = {
        "OK-ACCESS-KEY": api_key,
        "OK-ACCESS-SIGN": okx_sign(secret, timestamp, "GET", request_path),
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": passphrase,
        "Content-Type": "application/json",
    }
    payload = http_get(OKX_BASE + request_path, headers=headers)
    if str(payload.get("code", "")) != "0":
        raise RuntimeError(f"private GET {path} failed")
    data = payload.get("data")
    return data if isinstance(data, list) else []


def load_state() -> dict[str, Any]:
    empty = {
        "version": 1,
        "updated_at": None,
        "signal_cooldowns": {},
        "alert_cooldowns": {},
        "r_milestones": {},
        "open_positions": {},
        "pending_orders": {},
        "signal_fingerprints": {},
        "initialized": False,
    }
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return empty
        for key, default in empty.items():
            data.setdefault(key, default if not isinstance(default, dict) else {})
        return data
    except (OSError, json.JSONDecodeError):
        return empty


def save_state(state: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    state["updated_at"] = utc_iso()
    tmp_path = STATE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(json_safe(state), fh, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    os.replace(tmp_path, STATE_PATH)


def prune_cooldowns(mapping: dict[str, Any], now: int, ttl: int = COOLDOWN_SEC * 6) -> dict[str, int]:
    kept: dict[str, int] = {}
    for key, ts in (mapping or {}).items():
        stamp = int(fnum(ts, 0))
        if stamp > 0 and now - stamp <= ttl:
            kept[str(key)] = stamp
    return kept


def cooldown_active(mapping: dict[str, Any], key: str, now: int, ttl: int = COOLDOWN_SEC) -> bool:
    stamp = int(fnum((mapping or {}).get(key), 0))
    return stamp > 0 and now - stamp < ttl


def parse_candles(rows: list[Any]) -> dict[str, np.ndarray]:
    cleaned: list[list[float]] = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        cleaned.append(
            [
                fnum(row[0]),
                fnum(row[1]),
                fnum(row[2]),
                fnum(row[3]),
                fnum(row[4]),
                fnum(row[5]),
                fnum(row[7] if len(row) > 7 else row[6] if len(row) > 6 else 0.0),
                fnum(row[8] if len(row) > 8 else 1.0),
            ]
        )
    cleaned.sort(key=lambda item: item[0])
    if not cleaned:
        empty = np.array([], dtype=float)
        return {k: empty for k in ("ts", "o", "h", "l", "c", "vol", "quote", "confirm")}
    arr = np.array(cleaned, dtype=float)
    return {
        "ts": arr[:, 0],
        "o": arr[:, 1],
        "h": arr[:, 2],
        "l": arr[:, 3],
        "c": arr[:, 4],
        "vol": arr[:, 5],
        "quote": arr[:, 6],
        "confirm": arr[:, 7],
    }


def completed_view(candles: dict[str, np.ndarray], bar_ms: int | None = None, now_ms: int | None = None) -> dict[str, np.ndarray]:
    confirm = candles["confirm"]
    ts = candles.get("ts")
    if confirm.size == 0:
        mask = np.ones(candles["c"].shape, dtype=bool)
    else:
        mask = confirm >= 1.0
    if bar_ms and ts is not None and ts.size:
        now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        mask = mask & ((ts + int(bar_ms)) <= now_ms)
    if int(mask.sum()) >= 1:
        return {k: v[mask] for k, v in candles.items()}
    if candles["c"].size > 1:
        return {k: v[:-1] for k, v in candles.items()}
    return candles


def ema(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(values.shape, np.nan, dtype=float)
    if values.size == 0:
        return out
    alpha = 2.0 / (period + 1.0)
    seed_n = min(period, values.size)
    out[seed_n - 1] = float(np.mean(values[:seed_n]))
    for i in range(seed_n, values.size):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def sma(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(values.shape, np.nan, dtype=float)
    if values.size < period:
        return out
    kernel = np.ones(period, dtype=float) / period
    rolled = np.convolve(values, kernel, mode="valid")
    out[period - 1 :] = rolled
    return out


def rsi(values: np.ndarray, period: int = 14) -> np.ndarray:
    out = np.full(values.shape, np.nan, dtype=float)
    if values.size <= period:
        return out
    delta = np.diff(values)
    gains = np.clip(delta, 0.0, None)
    losses = np.clip(-delta, 0.0, None)
    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    if avg_loss == 0:
        out[period] = 100.0
    else:
        out[period] = 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    for i in range(period, delta.size):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            out[i + 1] = 100.0
        else:
            out[i + 1] = 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev_close = np.roll(close, 1)
    prev_close[0] = close[0]
    return np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    tr = true_range(high, low, close)
    out = np.full(tr.shape, np.nan, dtype=float)
    if tr.size < period:
        return out
    out[period - 1] = float(np.mean(tr[:period]))
    for i in range(period, tr.size):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> dict[str, np.ndarray]:
    n = close.size
    plus_di = np.full(n, np.nan)
    minus_di = np.full(n, np.nan)
    adx_v = np.full(n, np.nan)
    if n <= period * 2:
        return {"adx": adx_v, "plus_di": plus_di, "minus_di": minus_di}
    up = high[1:] - high[:-1]
    down = low[:-1] - low[1:]
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = true_range(high, low, close)[1:]
    atr_s = float(np.sum(tr[:period]))
    plus_s = float(np.sum(plus_dm[:period]))
    minus_s = float(np.sum(minus_dm[:period]))
    dx_vals: list[float] = []
    for i in range(period, tr.size + 1):
        if i > period:
            atr_s = atr_s - atr_s / period + tr[i - 1]
            plus_s = plus_s - plus_s / period + plus_dm[i - 1]
            minus_s = minus_s - minus_s / period + minus_dm[i - 1]
        pdi = 0.0 if atr_s == 0 else 100.0 * plus_s / atr_s
        mdi = 0.0 if atr_s == 0 else 100.0 * minus_s / atr_s
        idx = i
        plus_di[idx] = pdi
        minus_di[idx] = mdi
        denom = pdi + mdi
        dx_vals.append(0.0 if denom == 0 else 100.0 * abs(pdi - mdi) / denom)
        if len(dx_vals) == period:
            adx_v[idx] = float(np.mean(dx_vals))
        elif len(dx_vals) > period:
            adx_v[idx] = (adx_v[idx - 1] * (period - 1) + dx_vals[-1]) / period
    return {"adx": adx_v, "plus_di": plus_di, "minus_di": minus_di}


def macd(values: np.ndarray) -> dict[str, np.ndarray]:
    ema12 = ema(values, 12)
    ema26 = ema(values, 26)
    line = ema12 - ema26
    signal = ema(np.nan_to_num(line, nan=0.0), 9)
    hist = line - signal
    return {"macd": line, "signal": signal, "hist": hist}


def bollinger(values: np.ndarray, period: int = 20, k: float = 2.0) -> dict[str, np.ndarray]:
    mid = sma(values, period)
    std = np.full(values.shape, np.nan)
    for i in range(period - 1, values.size):
        std[i] = float(np.std(values[i - period + 1 : i + 1], ddof=0))
    upper = mid + k * std
    lower = mid - k * std
    width = np.where(mid == 0, np.nan, (upper - lower) / mid)
    return {"mid": mid, "upper": upper, "lower": lower, "width": width}


def last_valid(values: np.ndarray, default: float = float("nan")) -> float:
    if values.size == 0:
        return default
    for item in values[::-1]:
        if item == item:
            return float(item)
    return default


def rolling_vwap(candles: dict[str, np.ndarray], bars: int) -> float:
    close = candles["c"]
    high = candles["h"]
    low = candles["l"]
    vol = np.where(candles["quote"] > 0, candles["quote"], candles["vol"])
    if close.size == 0:
        return float("nan")
    n = min(bars, close.size)
    typical = (high[-n:] + low[-n:] + close[-n:]) / 3.0
    weights = vol[-n:]
    denom = float(np.sum(weights))
    if denom <= 0:
        return float(close[-1])
    return float(np.sum(typical * weights) / denom)


def swing_levels(high: np.ndarray, low: np.ndarray, lookback: int = 40, wing: int = 2) -> dict[str, list[float]]:
    highs: list[float] = []
    lows: list[float] = []
    n = high.size
    start = max(wing, n - lookback)
    for i in range(start, n - wing):
        if high[i] >= np.max(high[i - wing : i + wing + 1]):
            highs.append(float(high[i]))
        if low[i] <= np.min(low[i - wing : i + wing + 1]):
            lows.append(float(low[i]))
    return {"resistance": highs[-6:], "support": lows[-6:]}


def nearest_above(levels: list[float], price: float) -> float | None:
    above = [lv for lv in levels if lv > price * 1.0005]
    return min(above) if above else None


def nearest_below(levels: list[float], price: float) -> float | None:
    below = [lv for lv in levels if lv < price * 0.9995]
    return max(below) if below else None


def rsi_divergence(close: np.ndarray, rsi_v: np.ndarray) -> str:
    if close.size < 20 or rsi_v.size < 20:
        return "none"
    c1, c2 = close[-12:-6], close[-6:]
    r1, r2 = rsi_v[-12:-6], rsi_v[-6:]
    if np.any(np.isnan(r1)) or np.any(np.isnan(r2)):
        return "none"
    if float(np.max(c2)) > float(np.max(c1)) and float(np.max(r2)) < float(np.max(r1)) - 1.0:
        return "bearish"
    if float(np.min(c2)) < float(np.min(c1)) and float(np.min(r2)) > float(np.min(r1)) + 1.0:
        return "bullish"
    return "none"


def liquidity_sweep(high: np.ndarray, low: np.ndarray, close: np.ndarray, supports: list[float], resistances: list[float]) -> dict[str, bool]:
    swept_low = False
    swept_high = False
    if close.size < 6:
        return {"swept_low": False, "swept_high": False}
    recent_low = float(np.min(low[-4:]))
    recent_high = float(np.max(high[-4:]))
    last_close = float(close[-1])
    for lv in supports:
        if recent_low < lv and last_close > lv:
            swept_low = True
    for lv in resistances:
        if recent_high > lv and last_close < lv:
            swept_high = True
    return {"swept_low": swept_low, "swept_high": swept_high}


def analyze_tf(candles_raw: dict[str, np.ndarray], vwap_bars: int, bar_ms: int | None = None) -> dict[str, Any]:
    candles = completed_view(candles_raw, bar_ms=bar_ms)
    close, high, low, vol = candles["c"], candles["h"], candles["l"], candles["vol"]
    out: dict[str, Any] = {"bars": int(close.size)}
    if close.size < 55:
        out["ok"] = False
        return out
    ema20 = ema(close, 20)
    ema50 = ema(close, 50)
    rsi14 = rsi(close, 14)
    atr14 = atr(high, low, close, 14)
    adx_pack = adx(high, low, close, 14)
    macd_pack = macd(close)
    bb = bollinger(close, 20, 2.0)
    vol_sma = sma(vol, 20)
    levels = swing_levels(high, low)
    width = last_valid(bb["width"])
    width_hist = bb["width"][~np.isnan(bb["width"])]
    squeeze = False
    expansion = False
    if width_hist.size >= 20 and width == width:
        pct = float(np.percentile(width_hist[-50:], 20))
        pct_hi = float(np.percentile(width_hist[-50:], 80))
        squeeze = width <= pct
        expansion = width >= pct_hi
    last_close = float(close[-1])
    out.update(
        {
            "ok": True,
            "close": last_close,
            "ema20": last_valid(ema20),
            "ema50": last_valid(ema50),
            "rsi": last_valid(rsi14),
            "atr": last_valid(atr14),
            "adx": last_valid(adx_pack["adx"]),
            "plus_di": last_valid(adx_pack["plus_di"]),
            "minus_di": last_valid(adx_pack["minus_di"]),
            "macd": last_valid(macd_pack["macd"]),
            "macd_signal": last_valid(macd_pack["signal"]),
            "macd_hist": last_valid(macd_pack["hist"]),
            "macd_hist_prev": float(macd_pack["hist"][-2]) if macd_pack["hist"].size > 1 else float("nan"),
            "bb_mid": last_valid(bb["mid"]),
            "bb_upper": last_valid(bb["upper"]),
            "bb_lower": last_valid(bb["lower"]),
            "bb_width": width,
            "bb_squeeze": squeeze,
            "bb_expansion": expansion,
            "vwap": rolling_vwap(candles, vwap_bars),
            "vol_ratio": float(vol[-1] / vol_sma[-1]) if vol_sma[-1] == vol_sma[-1] and vol_sma[-1] > 0 else 1.0,
            "support": levels["support"],
            "resistance": levels["resistance"],
            "rsi_div": rsi_divergence(close, rsi14),
            "sweep": liquidity_sweep(high, low, close, levels["support"], levels["resistance"]),
            "trend": "bull" if last_valid(ema20) > last_valid(ema50) and last_close > last_valid(ema50) else (
                "bear" if last_valid(ema20) < last_valid(ema50) and last_close < last_valid(ema50) else "mixed"
            ),
        }
    )
    out["_series"] = {
        "close": close,
        "high": high,
        "low": low,
        "open": candles["o"],
        "ema20": ema20,
        "ema50": ema50,
        "rsi": rsi14,
        "atr": atr14,
        "ts": candles["ts"],
        "vol": vol,
        "macd_hist": macd_pack["hist"],
        "bb_width": bb["width"],
    }
    return out


def detect_regime(h4: dict[str, Any], h1: dict[str, Any]) -> str:
    if not h4.get("ok") or not h1.get("ok"):
        return "neutral"
    h4_bull = h4["ema20"] > h4["ema50"] and h4["close"] > h4["ema50"]
    h4_bear = h4["ema20"] < h4["ema50"] and h4["close"] < h4["ema50"]
    h1_bull = h1["ema20"] > h1["ema50"] and h1["close"] > h1["ema50"]
    h1_bear = h1["ema20"] < h1["ema50"] and h1["close"] < h1["ema50"]
    if h4_bull and h1_bull:
        return "bullish"
    if h4_bear and h1_bear:
        return "bearish"
    if h4_bull and (h1["close"] < h1["ema20"] or h1["ema20"] < h1["ema50"]):
        return "bullish_4h_pullback"
    if h4_bear and (h1["close"] > h1["ema20"] or h1["ema20"] > h1["ema50"]):
        return "bearish_4h_bounce"
    return "neutral"


def fetch_candles(inst_id: str, bar: str, limit: int) -> dict[str, np.ndarray]:
    rows = okx_public("/api/v5/market/candles", {"instId": inst_id, "bar": bar, "limit": str(limit)})
    return parse_candles(rows)


def fetch_completed_1m_path(inst_id: str, since_ts: int, now_ts: int) -> tuple[list[dict[str, float]], str | None]:
    """Backfill completed 1m candles after the previous scan. Missing data is a gap, not interpolated."""
    try:
        raw = fetch_candles(inst_id, "1m", 300)
    except Exception as exc:
        return [], f"fetch_failed:{type(exc).__name__}"
    if raw["ts"].size == 0:
        return [], "missing_1m"
    path: list[dict[str, float]] = []
    for i in range(int(raw["ts"].size)):
        ts_sec = int(raw["ts"][i] // 1000)
        confirm = float(raw["confirm"][i]) if raw["confirm"].size > i else 1.0
        if confirm < 1.0:
            continue
        if ts_sec <= since_ts or ts_sec > now_ts:
            continue
        path.append(
            {
                "ts": ts_sec,
                "open": float(raw["o"][i]),
                "high": float(raw["h"][i]),
                "low": float(raw["l"][i]),
                "close": float(raw["c"][i]),
            }
        )
    path.sort(key=lambda row: row["ts"])
    if not path and now_ts - since_ts > 180:
        return [], "gap_no_completed_1m"
    return path, None


def latest_ratio(path: str, inst_id: str) -> float | None:
    try:
        rows = okx_public(path, {"instId": inst_id, "period": "1H", "limit": "3"})
        if not rows:
            return None
        return fnum(rows[0][1], default=float("nan"))
    except Exception:
        return None


def taker_delta(inst_id: str) -> dict[str, float | None]:
    try:
        rows = okx_public(
            "/api/v5/rubik/stat/taker-volume-contract",
            {"instId": inst_id, "period": "1H", "limit": "6"},
        )
        buy = 0.0
        sell = 0.0
        for row in rows[:4]:
            sell += fnum(row[1])
            buy += fnum(row[2])
        total = buy + sell
        delta = 0.0 if total <= 0 else (buy - sell) / total
        return {"buy": buy, "sell": sell, "delta": delta}
    except Exception:
        return {"buy": None, "sell": None, "delta": None}


def oi_change(inst_id: str) -> float | None:
    try:
        rows = okx_public(
            "/api/v5/rubik/stat/contracts/open-interest-history",
            {"instId": inst_id, "period": "1H", "limit": "6"},
        )
        if len(rows) < 2:
            return None
        latest = fnum(rows[0][3] if len(rows[0]) > 3 else rows[0][1])
        prev = fnum(rows[min(4, len(rows) - 1)][3] if len(rows[0]) > 3 else rows[min(4, len(rows) - 1)][1])
        if prev <= 0:
            return None
        return (latest - prev) / prev
    except Exception:
        return None


def funding_rate(inst_id: str) -> float | None:
    try:
        rows = okx_public("/api/v5/public/funding-rate", {"instId": inst_id})
        if not rows:
            return None
        return fnum(rows[0].get("fundingRate"), default=float("nan"))
    except Exception:
        return None


def _ratio_history(path: str, inst_id: str, limit: int = 6) -> list[tuple[int, float]]:
    rows = okx_public(path, {"instId": inst_id, "period": "1H", "limit": str(limit)})
    out: list[tuple[int, float]] = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        out.append((int(fnum(row[0])), fnum(row[1], default=float("nan"))))
    return out


def fetch_smart_money_v5d(inst_id: str, h1_raw: dict[str, np.ndarray] | None = None) -> dict[str, Any]:
    missing: list[str] = []
    acct_hist: list[tuple[int, float]] = []
    pos_hist: list[tuple[int, float]] = []
    try:
        acct_hist = _ratio_history("/api/v5/rubik/stat/contracts/long-short-account-ratio-contract-top-trader", inst_id, 6)
    except Exception:
        missing.append("top_acct_ls")
    try:
        pos_hist = _ratio_history("/api/v5/rubik/stat/contracts/long-short-position-ratio-contract-top-trader", inst_id, 6)
    except Exception:
        missing.append("top_pos_ls")
    top_acct = acct_hist[0][1] if acct_hist else None
    top_pos = pos_hist[0][1] if pos_hist else None
    if top_acct is None:
        missing.append("top_acct_ls")
    if top_pos is None:
        missing.append("top_pos_ls")

    def _chg(hist: list[tuple[int, float]], bars: int) -> float | None:
        if len(hist) <= bars:
            return None
        latest = hist[0][1]
        prev = hist[bars][1]
        if latest != latest or prev != prev:
            return None
        return latest - prev

    taker = taker_delta(inst_id)
    if taker.get("delta") is None:
        missing.append("taker_delta")
    taker_persist = None
    try:
        rows = okx_public(
            "/api/v5/rubik/stat/taker-volume-contract",
            {"instId": inst_id, "period": "1H", "limit": "6"},
        )
        deltas: list[float] = []
        for row in rows[:4]:
            sell = fnum(row[1])
            buy = fnum(row[2])
            total = buy + sell
            deltas.append(0.0 if total <= 0 else (buy - sell) / total)
        if len(deltas) >= 3:
            taker_persist = bool(deltas[0] > 0 and deltas[1] > 0 and deltas[0] >= deltas[1]) or bool(
                deltas[0] < 0 and deltas[1] < 0 and deltas[0] <= deltas[1]
            )
    except Exception:
        missing.append("taker_history")

    oi_change_contracts = None
    oi_change_usd = None
    try:
        rows = okx_public(
            "/api/v5/rubik/stat/contracts/open-interest-history",
            {"instId": inst_id, "period": "1H", "limit": "6"},
        )
        if len(rows) >= 2:
            latest_c = fnum(rows[0][1])
            prev_c = fnum(rows[min(4, len(rows) - 1)][1])
            latest_usd = fnum(rows[0][3] if len(rows[0]) > 3 else rows[0][1])
            prev_usd = fnum(rows[min(4, len(rows) - 1)][3] if len(rows[0]) > 3 else rows[min(4, len(rows) - 1)][1])
            if prev_c > 0:
                oi_change_contracts = (latest_c - prev_c) / prev_c
            if prev_usd > 0:
                oi_change_usd = (latest_usd - prev_usd) / prev_usd
        else:
            missing.append("oi")
    except Exception:
        missing.append("oi")

    funding = None
    funding_8h = None
    funding_interval_h = None
    try:
        rows = okx_public("/api/v5/public/funding-rate", {"instId": inst_id})
        if rows:
            row = rows[0]
            funding = fnum(row.get("fundingRate"), default=float("nan"))
            prev_ts = fnum(row.get("prevFundingTime"))
            fund_ts = fnum(row.get("fundingTime"))
            next_ts = fnum(row.get("nextFundingTime"))
            interval_ms = 0.0
            if prev_ts > 0 and fund_ts > prev_ts:
                interval_ms = fund_ts - prev_ts
            elif fund_ts > 0 and next_ts > fund_ts:
                interval_ms = next_ts - fund_ts
            funding_interval_h = (interval_ms / 3600000.0) if interval_ms > 0 else 8.0
            if funding == funding and funding_interval_h > 0:
                funding_8h = funding * (8.0 / funding_interval_h)
        else:
            missing.append("funding")
    except Exception:
        missing.append("funding")

    price_change_1h = None
    if h1_raw and h1_raw.get("c") is not None and h1_raw["c"].size >= 2:
        prev_close = float(h1_raw["c"][-2])
        last_close = float(h1_raw["c"][-1])
        if prev_close > 0:
            price_change_1h = (last_close - prev_close) / prev_close

    # Unique missing labels, keep order.
    seen: set[str] = set()
    missing_unique = []
    for item in missing:
        if item not in seen:
            seen.add(item)
            missing_unique.append(item)

    return {
        "top_acct_ls": top_acct,
        "top_pos_ls": top_pos,
        "top_acct_chg_1h": _chg(acct_hist, 1),
        "top_acct_chg_4h": _chg(acct_hist, 4),
        "top_pos_chg_1h": _chg(pos_hist, 1),
        "top_pos_chg_4h": _chg(pos_hist, 4),
        "taker_buy": taker.get("buy"),
        "taker_sell": taker.get("sell"),
        "taker_delta": taker.get("delta"),
        "taker_persistent": taker_persist,
        "oi_change": oi_change_usd if oi_change_usd is not None else oi_change_contracts,
        "oi_change_contracts": oi_change_contracts,
        "oi_change_usd": oi_change_usd,
        "price_change_1h": price_change_1h,
        "funding": funding,
        "funding_8h": funding_8h,
        "funding_interval_h": funding_interval_h,
        "missing": missing_unique,
    }


def assess_symbol_freshness(m15_raw: dict[str, np.ndarray], h1_raw: dict[str, np.ndarray], market: dict[str, Any]) -> dict[str, Any]:
    from freshness import assess_market_freshness

    ticker_age = market.get("ticker_age_sec")
    return assess_market_freshness(m15_raw, h1_raw, ticker_age_sec=ticker_age)


def discover_top50() -> list[dict[str, Any]]:
    instruments = okx_public("/api/v5/public/instruments", {"instType": "SWAP"})
    tickers = okx_public("/api/v5/market/tickers", {"instType": "SWAP"})
    meta = {row.get("instId"): row for row in instruments if isinstance(row, dict)}
    eligible: list[dict[str, Any]] = []
    for ticker in tickers:
        if not isinstance(ticker, dict):
            continue
        inst_id = str(ticker.get("instId") or "")
        info = meta.get(inst_id) or {}
        if info.get("settleCcy") != "USDT" or info.get("state") != "live" or info.get("ctType") != "linear":
            continue
        if str(info.get("instCategory") or "1") not in {"1", ""}:
            continue
        if str(info.get("ruleType") or "normal") not in {"normal", ""}:
            continue
        base = inst_id.split("-")[0]
        if base in STABLE_BASES:
            continue
        last = fnum(ticker.get("last"))
        bid = fnum(ticker.get("bidPx"))
        ask = fnum(ticker.get("askPx"))
        if last <= 0 or bid <= 0 or ask <= 0 or ask < bid:
            continue
        mid = (bid + ask) / 2.0
        spread_bps = (ask - bid) / mid * 10000.0
        volume_usd = fnum(ticker.get("volCcy24h")) * last
        if volume_usd < MIN_VOLUME_USD or spread_bps > MAX_SPREAD_BPS:
            continue
        eligible.append(
            {
                "instId": inst_id,
                "last": last,
                "bid": bid,
                "ask": ask,
                "spread_bps": spread_bps,
                "volume_usd": volume_usd,
                "open24h": fnum(ticker.get("open24h")),
                "high24h": fnum(ticker.get("high24h")),
                "low24h": fnum(ticker.get("low24h")),
            }
        )
    eligible.sort(key=lambda row: row["volume_usd"], reverse=True)
    return eligible[:TOP_N]


def cost_adjusted_rr(entry: float, stop: float, target: float) -> float:
    risk = abs(entry - stop)
    reward = abs(target - entry)
    cost = entry * (MAKER_FEE + TAKER_FEE + SLIPPAGE)
    denom = risk + cost
    if denom <= 0:
        return 0.0
    return (reward - cost) / denom


def pullback_complete(m15: dict[str, Any], side: str) -> bool:
    series = m15.get("_series") or {}
    close = series.get("close")
    low = series.get("low")
    high = series.get("high")
    open_ = series.get("open")
    ema20 = series.get("ema20")
    rsi_v = series.get("rsi")
    if close is None or close.size < 8:
        return False
    ema_now = float(ema20[-1])
    if side == "long":
        touched = float(np.min(low[-6:])) <= ema_now * 1.003
        recovered = float(close[-1]) >= ema_now and float(close[-1]) > float(open_[-1])
        rsi_ok = last_valid(rsi_v) >= 42
        return bool(touched and recovered and rsi_ok)
    touched = float(np.max(high[-6:])) >= ema_now * 0.997
    recovered = float(close[-1]) <= ema_now and float(close[-1]) < float(open_[-1])
    rsi_ok = last_valid(rsi_v) <= 58
    return bool(touched and recovered and rsi_ok)


def failed_retest(m15: dict[str, Any], side: str) -> dict[str, Any] | None:
    series = m15.get("_series") or {}
    close = series.get("close")
    high = series.get("high")
    low = series.get("low")
    if close is None or close.size < 20:
        return None
    window = 16
    start = close.size - window
    if side == "long":
        for i in range(start + 12, close.size - 2):
            prior_high = float(np.max(high[i - 12 : i]))
            if float(close[i]) > prior_high:
                retest_slice_low = low[i + 1 : -1]
                if retest_slice_low.size == 0:
                    continue
                retest_low = float(np.min(retest_slice_low))
                if retest_low <= prior_high * 1.002 and float(close[-1]) > prior_high and retest_low >= prior_high * 0.992:
                    return {"level": prior_high, "extreme": retest_low}
    else:
        for i in range(start + 12, close.size - 2):
            prior_low = float(np.min(low[i - 12 : i]))
            if float(close[i]) < prior_low:
                retest_slice_high = high[i + 1 : -1]
                if retest_slice_high.size == 0:
                    continue
                retest_high = float(np.max(retest_slice_high))
                if retest_high >= prior_low * 0.998 and float(close[-1]) < prior_low and retest_high <= prior_low * 1.008:
                    return {"level": prior_low, "extreme": retest_high}
    return None


def build_targets(side: str, entry: float, stop: float, h1: dict[str, Any], h4: dict[str, Any]) -> tuple[float, float]:
    risk = abs(entry - stop)
    supports = list(h1.get("support") or []) + list(h4.get("support") or [])
    resistances = list(h1.get("resistance") or []) + list(h4.get("resistance") or [])
    if side == "long":
        near = nearest_above(resistances, entry) or (entry + 1.2 * risk)
        main = None
        further = [lv for lv in resistances if lv > near * 1.001]
        if further:
            main = min(further)
        main = main or (entry + 2.4 * risk)
        if near <= entry:
            near = entry + 1.2 * risk
        if main <= near:
            main = entry + max(2.4 * risk, (near - entry) * 1.6)
        return float(near), float(main)
    near = nearest_below(supports, entry) or (entry - 1.2 * risk)
    further = [lv for lv in supports if lv < near * 0.999]
    main = max(further) if further else (entry - 2.4 * risk)
    if near >= entry:
        near = entry - 1.2 * risk
    if main >= near:
        main = entry - max(2.4 * risk, (entry - near) * 1.6)
    return float(near), float(main)


def smart_money_against(side: str, sm: dict[str, Any]) -> bool:
    acct = sm.get("top_acct_ls")
    pos = sm.get("top_pos_ls")
    delta = sm.get("taker_delta")
    if acct is None or pos is None or delta is None:
        return False
    if side == "long":
        traders_against = acct < 0.92 and pos < 0.92
        taker_against = delta < -0.08
    else:
        traders_against = acct > 1.08 and pos > 1.08
        taker_against = delta > 0.08
    return bool(traders_against and taker_against)


def score_candidate(side: str, mode: str, h4: dict[str, Any], h1: dict[str, Any], m15: dict[str, Any], sm: dict[str, Any], regime: str, rr_near: float, rr_main: float) -> dict[str, Any]:
    score = 0.0
    reasons: list[str] = []

    aligned = (side == "long" and h4["trend"] == "bull" and h1["trend"] == "bull") or (
        side == "short" and h4["trend"] == "bear" and h1["trend"] == "bear"
    )
    if aligned:
        score += 18
        reasons.append("4H/1H trend aligned")
    elif (side == "long" and h4["trend"] == "bull") or (side == "short" and h4["trend"] == "bear"):
        score += 10
        reasons.append("4H trend aligned")

    if mode == "A":
        score += 14
        reasons.append("Mode A pullback completion")
    else:
        score += 13
        reasons.append("Mode B failed retest")

    adx1 = h1.get("adx") or 0.0
    if adx1 >= 25:
        score += 10
        reasons.append("1H ADX strong")
    elif adx1 >= 18:
        score += 7
    elif adx1 >= 15:
        score += 3
    else:
        reasons.append("1H ADX chop")

    rsi1 = h1.get("rsi") or 50.0
    rsi15 = m15.get("rsi") or 50.0
    if side == "long" and 42 <= rsi1 <= 68 and rsi15 >= 45:
        score += 8
    elif side == "short" and 32 <= rsi1 <= 58 and rsi15 <= 55:
        score += 8
    else:
        score += 3

    hist = h1.get("macd_hist") or 0.0
    hist_prev = h1.get("macd_hist_prev") or 0.0
    if side == "long" and hist >= hist_prev:
        score += 6
    elif side == "short" and hist <= hist_prev:
        score += 6
    else:
        score += 2

    if (side == "long" and h1.get("rsi_div") == "bullish") or (side == "short" and h1.get("rsi_div") == "bearish"):
        score += 4
        reasons.append("1H RSI divergence supportive")
    elif (side == "long" and h1.get("rsi_div") == "bearish") or (side == "short" and h1.get("rsi_div") == "bullish"):
        score -= 4

    vol_ratio = h1.get("vol_ratio") or 1.0
    if vol_ratio >= 1.2:
        score += 6
    elif vol_ratio >= 0.9:
        score += 4
    else:
        score += 1

    vwap = h1.get("vwap")
    if vwap == vwap:
        if side == "long" and h1["close"] >= vwap:
            score += 4
        elif side == "short" and h1["close"] <= vwap:
            score += 4

    if h1.get("bb_expansion"):
        score += 4
    elif h1.get("bb_squeeze"):
        score += 1
    else:
        score += 2

    sweep = h1.get("sweep") or {}
    if side == "long" and sweep.get("swept_low"):
        score += 5
        reasons.append("sell-side liquidity sweep")
    elif side == "short" and sweep.get("swept_high"):
        score += 5
        reasons.append("buy-side liquidity sweep")
    else:
        score += 2

    acct = sm.get("top_acct_ls")
    pos = sm.get("top_pos_ls")
    delta = sm.get("taker_delta")
    oi = sm.get("oi_change")
    funding = sm.get("funding")
    if acct is not None and pos is not None:
        if side == "long" and acct >= 1.0 and pos >= 1.0:
            score += 7
        elif side == "short" and acct <= 1.0 and pos <= 1.0:
            score += 7
        elif side == "long" and (acct >= 1.0 or pos >= 1.0):
            score += 4
        elif side == "short" and (acct <= 1.0 or pos <= 1.0):
            score += 4
        else:
            score += 1
    else:
        score += 3
    if delta is not None:
        if side == "long" and delta > 0.04:
            score += 5
        elif side == "short" and delta < -0.04:
            score += 5
        elif abs(delta) <= 0.04:
            score += 2
    else:
        score += 2
    if oi is not None:
        if oi > 0.01:
            score += 3
        elif oi > -0.01:
            score += 2
    if funding is not None:
        if side == "long" and funding > 0.0008:
            score -= 3
            reasons.append("funding extreme long")
        elif side == "short" and funding < -0.0008:
            score -= 3
            reasons.append("funding extreme short")
        elif abs(funding) <= 0.0003:
            score += 2

    if rr_near >= 1.0:
        score += 4
    elif rr_near >= 0.85:
        score += 2
    if rr_main >= 2.5:
        score += 4
    elif rr_main >= 2.0:
        score += 3

    if regime == "bullish" and side == "long":
        score += 4
    elif regime == "bearish" and side == "short":
        score += 4
    elif regime == "bullish_4h_pullback" and side == "long":
        score += 3
    elif regime == "bearish_4h_bounce" and side == "short":
        score += 3
    elif regime in {"bullish", "bullish_4h_pullback"} and side == "short":
        score -= 4
    elif regime in {"bearish", "bearish_4h_bounce"} and side == "long":
        score -= 4

    score = float(max(0.0, min(100.0, score)))
    if score >= 75:
        tier = "HIGH"
    elif score >= 65:
        tier = "STANDARD"
    else:
        tier = "LOW"
    return {"composite_score": round(score, 2), "conviction": tier, "reasons": reasons}


def evaluate_symbol(market: dict[str, Any], regime: str) -> dict[str, Any]:
    inst_id = market["instId"]
    h4_raw = fetch_candles(inst_id, "4H", 120)
    h1_raw = fetch_candles(inst_id, "1H", 168)
    m15_raw = fetch_candles(inst_id, "15m", 192)
    h4 = analyze_tf(h4_raw, 6, bar_ms=4 * 60 * 60 * 1000)
    h1 = analyze_tf(h1_raw, 24, bar_ms=60 * 60 * 1000)
    m15 = analyze_tf(m15_raw, 96, bar_ms=15 * 60 * 1000)
    sm = {
        "top_acct_ls": latest_ratio("/api/v5/rubik/stat/contracts/long-short-account-ratio-contract-top-trader", inst_id),
        "top_pos_ls": latest_ratio("/api/v5/rubik/stat/contracts/long-short-position-ratio-contract-top-trader", inst_id),
        **{f"taker_{k}" if k != "delta" else "taker_delta": v for k, v in taker_delta(inst_id).items()},
        "oi_change": oi_change(inst_id),
        "funding": funding_rate(inst_id),
    }
    result: dict[str, Any] = {
        "instId": inst_id,
        "last": market["last"],
        "spread_bps": round(market["spread_bps"], 3),
        "volume_usd": round(market["volume_usd"], 2),
        "ready": False,
        "status": "NO_SETUP",
        "regime": regime,
        "smart_money": {k: (None if v is None or (isinstance(v, float) and v != v) else v) for k, v in sm.items()},
    }
    if not (h4.get("ok") and h1.get("ok") and m15.get("ok")):
        result["status"] = "INSUFFICIENT_BARS"
        return result

    chop = bool(h1["adx"] < ADX_CHOP)
    extreme_chop = bool(h1["adx"] < ADX_EXTREME_CHOP or (chop and h1.get("bb_squeeze")))
    indicators = {
        "h4": {k: h4[k] for k in ("close", "ema20", "ema50", "adx", "rsi", "atr", "trend", "macd_hist", "bb_squeeze")},
        "h1": {
            k: h1[k]
            for k in (
                "close",
                "ema20",
                "ema50",
                "adx",
                "rsi",
                "atr",
                "trend",
                "macd",
                "macd_signal",
                "macd_hist",
                "bb_width",
                "bb_squeeze",
                "bb_expansion",
                "vwap",
                "vol_ratio",
                "rsi_div",
                "sweep",
            )
        },
        "m15": {k: m15[k] for k in ("close", "ema20", "ema50", "rsi", "atr", "trend", "macd_hist")},
        "chop": chop,
        "extreme_chop": extreme_chop,
    }
    result["indicators"] = indicators

    last = float(market["last"])
    atr1h = float(h1["atr"])
    candidates: list[dict[str, Any]] = []

    for side in ("long", "short"):
        mode_a = False
        if side == "long":
            mode_a = h4["trend"] == "bull" and h1["trend"] == "bull" and pullback_complete(m15, "long")
        else:
            mode_a = h4["trend"] == "bear" and h1["trend"] == "bear" and pullback_complete(m15, "short")
        if mode_a:
            entry = last
            if abs(entry - last) <= 1.5 * atr1h:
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
                near, main = build_targets(side, entry, stop, h1, h4)
                candidates.append(
                    {
                        "mode": "A",
                        "side": side,
                        "entry": entry,
                        "stop": stop,
                        "tp_near": near,
                        "tp_main": main,
                    }
                )

        mode_b_ok = False
        if side == "long":
            mode_b_ok = h4["trend"] == "bull" and h1["close"] > h1["ema50"]
        else:
            mode_b_ok = h4["trend"] == "bear" and h1["close"] < h1["ema50"]
        retest = failed_retest(m15, side) if mode_b_ok else None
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
                near, main = build_targets(side, entry, stop, h1, h4)
                candidates.append(
                    {
                        "mode": "B",
                        "side": side,
                        "entry": entry,
                        "stop": stop,
                        "tp_near": near,
                        "tp_main": main,
                    }
                )

    best: dict[str, Any] | None = None
    for cand in candidates:
        rr_near = cost_adjusted_rr(cand["entry"], cand["stop"], cand["tp_near"])
        rr_main = cost_adjusted_rr(cand["entry"], cand["stop"], cand["tp_main"])
        scored = score_candidate(
            cand["side"], cand["mode"], h4, h1, m15, sm, regime, rr_near, rr_main
        )
        rr_ok = (rr_near >= 1.0 and rr_main >= 2.0) or (
            rr_near >= 0.85 and rr_main >= 2.5 and scored["composite_score"] >= 70
        )
        packed = {
            **cand,
            "rr_near": round(rr_near, 3),
            "rr_main": round(rr_main, 3),
            "rr_ok": rr_ok,
            **scored,
        }
        if best is None or packed["composite_score"] > best["composite_score"] or (
            packed["composite_score"] == best["composite_score"] and packed["rr_main"] > best["rr_main"]
        ):
            best = packed

    if not best:
        result["status"] = "NO_SETUP"
        return result

    against = smart_money_against(best["side"], sm)
    ready = bool(
        best["rr_ok"]
        and best["composite_score"] >= MIN_SCORE
        and not extreme_chop
        and not against
    )
    result.update(
        {
            "setup": best,
            "smart_money_against": against,
            "ready": ready,
            "status": "READY" if ready else "FILTERED",
        }
    )
    if not best["rr_ok"]:
        result["status"] = "RR_FAIL"
    elif extreme_chop:
        result["status"] = "EXTREME_CHOP"
    elif against:
        result["status"] = "SMART_MONEY_AGAINST"
    elif best["composite_score"] < MIN_SCORE:
        result["status"] = "LOW_SCORE"
    return result


def scan_top50(evaluator: Any | None = None) -> dict[str, Any]:
    started = time.time()
    universe = discover_top50()
    log(f"Top-50 universe size={len(universe)}")
    btc_h4 = analyze_tf(fetch_candles("BTC-USDT-SWAP", "4H", 120), 6, bar_ms=4 * 60 * 60 * 1000)
    btc_h1_raw = fetch_candles("BTC-USDT-SWAP", "1H", 168)
    btc_h1 = analyze_tf(btc_h1_raw, 24, bar_ms=60 * 60 * 1000)
    regime = detect_regime(btc_h4, btc_h1)
    btc_move = 0.0
    if btc_h1_raw["c"].size:
        o = float(btc_h1_raw["o"][-1])
        c = float(btc_h1_raw["c"][-1])
        if o > 0:
            btc_move = abs(c - o) / o * 100.0
    log(f"BTC regime={regime} 1H_move={btc_move:.3f}%")

    results: list[dict[str, Any]] = []
    errors: list[str] = []
    eval_fn = evaluator or evaluate_symbol
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(eval_fn, row, regime): row["instId"] for row in universe}
        for fut in as_completed(futures):
            inst_id = futures[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                errors.append(f"{inst_id}:{type(exc).__name__}")
                results.append({"instId": inst_id, "ready": False, "status": "ERROR"})
    results.sort(key=lambda row: ((row.get("setup") or {}).get("composite_score") or 0.0), reverse=True)
    elapsed = time.time() - started
    ready = [row for row in results if row.get("ready")]
    log(f"Scan finished in {elapsed:.2f}s scanned={len(results)} ready={len(ready)} errors={len(errors)}")
    return {
        "elapsed_sec": round(elapsed, 3),
        "regime": regime,
        "btc_1h_move_pct": round(btc_move, 4),
        "btc_h4": {k: btc_h4.get(k) for k in ("ok", "close", "ema20", "ema50", "adx", "atr", "trend", "bb_width", "bb_squeeze", "bb_expansion", "vol_ratio")},
        "btc_h1": {k: btc_h1.get(k) for k in ("ok", "close", "ema20", "ema50", "adx", "atr", "trend", "bb_width", "bb_squeeze", "bb_expansion", "vol_ratio")},
        "universe": [row["instId"] for row in universe],
        "results": results,
        "ready": ready,
        "errors": errors,
    }


def position_side(pos: dict[str, Any]) -> str:
    pos_side = str(pos.get("posSide") or "net")
    qty = fnum(pos.get("pos"))
    if pos_side == "long":
        return "long"
    if pos_side == "short":
        return "short"
    return "long" if qty >= 0 else "short"


def position_key(pos: dict[str, Any]) -> str:
    pos_id = str(pos.get("posId") or "")
    inst_id = str(pos.get("instId") or "")
    side = position_side(pos)
    if pos_id:
        return f"{pos_id}:{inst_id}:{side}"
    return f"{inst_id}:{side}:{fnum(pos.get('avgPx')):.8f}"


def is_entry_order(order: dict[str, Any]) -> bool:
    if str(order.get("reduceOnly") or "").lower() in {"true", "1"}:
        return False
    ord_type = str(order.get("ordType") or "")
    if ord_type not in {"limit", "post_only", "optimal_limit_ioc"}:
        return False
    inst_id = str(order.get("instId") or "")
    return inst_id.endswith("-USDT-SWAP")


def collect_stop_prices(positions: list[dict[str, Any]], algos: list[dict[str, Any]]) -> dict[str, float]:
    stops: dict[str, float] = {}
    for pos in positions:
        key = position_key(pos)
        side = position_side(pos)
        attached = pos.get("closeOrderAlgo") or []
        prices: list[float] = []
        if isinstance(attached, list):
            for algo in attached:
                sl = fnum(algo.get("slTriggerPx"))
                if sl > 0:
                    prices.append(sl)
        inst_id = str(pos.get("instId") or "")
        pos_side = str(pos.get("posSide") or "net")
        for algo in algos:
            if str(algo.get("instId") or "") != inst_id:
                continue
            sl = fnum(algo.get("slTriggerPx"))
            if sl <= 0:
                continue
            algo_side = str(algo.get("side") or "")
            algo_pos_side = str(algo.get("posSide") or "net")
            reduce_only = str(algo.get("reduceOnly") or "").lower() in {"true", "1"}
            close_fraction = fnum(algo.get("closeFraction"))
            if pos_side in {"long", "short"} and algo_pos_side not in {pos_side, "net", ""}:
                continue
            if side == "long" and algo_side == "sell" and (reduce_only or close_fraction > 0 or sl < fnum(pos.get("markPx") or pos.get("avgPx"))):
                prices.append(sl)
            if side == "short" and algo_side == "buy" and (reduce_only or close_fraction > 0 or sl > fnum(pos.get("markPx") or pos.get("avgPx"))):
                prices.append(sl)
        if prices:
            mark = fnum(pos.get("markPx") or pos.get("last") or pos.get("avgPx"))
            if side == "long":
                valid = [px for px in prices if px < mark] or prices
                stops[key] = max(valid)
            else:
                valid = [px for px in prices if px > mark] or prices
                stops[key] = min(valid)
    return stops


def live_r(side: str, entry: float, mark: float, stop: float | None) -> float | None:
    if stop is None or entry <= 0 or stop <= 0:
        return None
    if side == "long":
        risk = entry - stop
        if risk <= 0:
            return None
        return (mark - entry) / risk
    risk = stop - entry
    if risk <= 0:
        return None
    return (entry - mark) / risk


def usdt_equity(balance_rows: list[Any]) -> dict[str, float]:
    total_eq = 0.0
    usdt_eq = 0.0
    if balance_rows:
        row = balance_rows[0] if isinstance(balance_rows[0], dict) else {}
        total_eq = fnum(row.get("totalEq"))
        for detail in row.get("details") or []:
            if str(detail.get("ccy") or "") == "USDT":
                usdt_eq = fnum(detail.get("eq") or detail.get("cashBal") or detail.get("availEq"))
                break
    return {"usdt_eq": usdt_eq, "total_eq": total_eq}


def fetch_private_snapshot() -> dict[str, Any]:
    balance = okx_private_get("/api/v5/account/balance")
    positions_raw = okx_private_get("/api/v5/account/positions", {"instType": "SWAP"})
    pending = okx_private_get("/api/v5/trade/orders-pending", {"instType": "SWAP"})
    algos: list[dict[str, Any]] = []
    for ord_type in ("conditional,oco", "trigger", "move_order_stop"):
        try:
            rows = okx_private_get(
                "/api/v5/trade/orders-algo-pending",
                {"ordType": ord_type, "instType": "SWAP"},
            )
            algos.extend([row for row in rows if isinstance(row, dict)])
        except Exception:
            if ord_type == "conditional,oco":
                raise
    positions = []
    for pos in positions_raw:
        if not isinstance(pos, dict):
            continue
        if abs(fnum(pos.get("pos"))) <= 0:
            continue
        if not str(pos.get("instId") or "").endswith("-USDT-SWAP"):
            continue
        positions.append(pos)
    entries = [row for row in pending if isinstance(row, dict) and is_entry_order(row)]
    return {
        "equity": usdt_equity(balance),
        "positions": positions,
        "pending_entries": entries,
        "algos": algos,
        "stops": collect_stop_prices(positions, algos),
    }


def webhook_sign(secret: str, timestamp: int, body: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.{body}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def send_webhook(payload: dict[str, Any], dry_run: bool) -> bool:
    body = json.dumps(json_safe(payload), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    if dry_run:
        log(f"DRY-RUN webhook skipped event={payload.get('event')}")
        return True
    url = env_secret("WEBHOOK_URL")
    secret = env_secret("WEBHOOK_SECRET")
    if not url or not secret:
        log("Webhook skipped: missing WEBHOOK_URL or WEBHOOK_SECRET")
        return False
    timestamp = unix_ts()
    headers = {
        "Content-Type": "application/json",
        "X-OKX-Daemon-Signature": webhook_sign(secret, timestamp, body),
    }
    last_err = "webhook failed"
    for attempt in range(3):
        try:
            resp = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=HTTP_TIMEOUT)
            if 200 <= resp.status_code < 300:
                log(f"Webhook delivered event={payload.get('event')} status={resp.status_code}")
                return True
            last_err = f"HTTP {resp.status_code}"
        except requests.RequestException as exc:
            last_err = type(exc).__name__
        time.sleep(0.6 * (attempt + 1))
    log(f"Webhook delivery failed event={payload.get('event')} err={last_err}")
    return False


def emit_alert(state: dict[str, Any], key: str, payload: dict[str, Any], dry_run: bool, now: int, once: bool = False) -> None:
    if once:
        fired = set(state.get("r_milestones", {}).get(payload.get("position_key") or "", []))
        milestone = payload.get("milestone")
        if milestone and milestone in fired:
            return
    elif cooldown_active(state.get("alert_cooldowns") or {}, key, now):
        return
    if send_webhook(payload, dry_run=dry_run):
        if once:
            pos_key = str(payload.get("position_key") or "")
            milestone = str(payload.get("milestone") or "")
            current = list(state.setdefault("r_milestones", {}).get(pos_key) or [])
            if milestone and milestone not in current:
                current.append(milestone)
            state["r_milestones"][pos_key] = current
        else:
            state.setdefault("alert_cooldowns", {})[key] = now


def run_watchdog(state: dict[str, Any], snapshot: dict[str, Any], btc_move: float, dry_run: bool) -> dict[str, Any]:
    now = unix_ts()
    positions = snapshot["positions"]
    stops = snapshot["stops"]
    pending = snapshot["pending_entries"]
    prev_positions = state.get("open_positions") or {}
    current_map: dict[str, Any] = {}
    alerts = 0

    for pos in positions:
        key = position_key(pos)
        side = position_side(pos)
        entry = fnum(pos.get("avgPx"))
        mark = fnum(pos.get("markPx") or pos.get("last"))
        stop = stops.get(key)
        r_mult = live_r(side, entry, mark, stop)
        current_map[key] = {
            "instId": pos.get("instId"),
            "posSide": side,
            "avgPx": entry,
            "markPx": mark,
            "pos": fnum(pos.get("pos")),
            "sl": stop,
            "r": r_mult,
            "upl": fnum(pos.get("upl")),
        }
        base_payload = {
            "strategy": snapshot.get("strategy") or "V5-C",
            "event": "POSITION_ALERT",
            "ts": now,
            "instId": pos.get("instId"),
            "posSide": side,
            "position_key": key,
            "entry": entry,
            "mark": mark,
            "sl": stop,
            "r_multiple": None if r_mult is None else round(r_mult, 4),
        }
        if stop is None:
            emit_alert(
                state,
                f"{key}:NO_SL",
                {**base_payload, "condition": "NO_EXCHANGE_SL"},
                dry_run,
                now,
            )
            alerts += 1
        if r_mult is not None:
            if r_mult <= R_ADVERSE:
                emit_alert(
                    state,
                    f"{key}:R_ADVERSE",
                    {**base_payload, "condition": "R_LE_NEG_0_65"},
                    dry_run,
                    now,
                )
                alerts += 1
            for milestone in R_MILESTONES:
                if r_mult >= milestone:
                    label = f"+{milestone:.1f}R"
                    emit_alert(
                        state,
                        f"{key}:{label}",
                        {**base_payload, "condition": "R_MILESTONE", "milestone": label},
                        dry_run,
                        now,
                        once=True,
                    )

    if state.get("initialized"):
        for old_key, old in prev_positions.items():
            if old_key not in current_map:
                emit_alert(
                    state,
                    f"{old_key}:CLOSED",
                    {
                        "strategy": snapshot.get("strategy") or "V5-C",
                        "event": "POSITION_ALERT",
                        "condition": "POSITION_CLOSED",
                        "ts": now,
                        "position_key": old_key,
                        "instId": old.get("instId"),
                        "posSide": old.get("posSide"),
                        "entry": old.get("avgPx"),
                        "last_sl": old.get("sl"),
                    },
                    dry_run,
                    now,
                )
                alerts += 1
                state.get("r_milestones", {}).pop(old_key, None)

    now_ms = int(time.time() * 1000)
    pending_map: dict[str, Any] = {}
    for order in pending:
        ord_id = str(order.get("ordId") or "")
        ctime = int(fnum(order.get("cTime"), 0))
        pending_map[ord_id] = {
            "instId": order.get("instId"),
            "side": order.get("side"),
            "px": fnum(order.get("px")),
            "sz": fnum(order.get("sz")),
            "cTime": ctime,
        }
        if ctime > 0 and now_ms - ctime >= PENDING_STALE_SEC * 1000:
            emit_alert(
                state,
                f"PENDING:{ord_id}:STALE",
                {
                    "strategy": snapshot.get("strategy") or "V5-C",
                    "event": "POSITION_ALERT",
                    "condition": "PENDING_ENTRY_OLDER_THAN_12H",
                    "ts": now,
                    "ordId": ord_id,
                    "instId": order.get("instId"),
                    "side": order.get("side"),
                    "px": fnum(order.get("px")),
                    "age_hours": round((now_ms - ctime) / 3600000.0, 2),
                },
                dry_run,
                now,
            )
            alerts += 1

    if positions and btc_move >= BTC_SHOCK_PCT:
        emit_alert(
            state,
            "BTC_SHOCK",
            {
                "strategy": snapshot.get("strategy") or "V5-C",
                "event": "BTC_SHOCK_ALERT",
                "condition": "BTC_1H_MOVE_GE_1_5",
                "ts": now,
                "btc_1h_move_pct": round(btc_move, 4),
                "open_positions": len(positions),
            },
            dry_run,
            now,
        )
        alerts += 1

    state["open_positions"] = current_map
    state["pending_orders"] = pending_map
    state["initialized"] = True
    live_keys = set(current_map)
    state["r_milestones"] = {k: v for k, v in (state.get("r_milestones") or {}).items() if k in live_keys}
    return {"alerts_considered": alerts, "open_positions": len(positions), "pending_entries": len(pending)}


def public_btc_move() -> float:
    candles = completed_view(fetch_candles("BTC-USDT-SWAP", "1H", 3), bar_ms=60 * 60 * 1000)
    if candles["c"].size == 0:
        return 0.0
    open_px = float(candles["o"][-1])
    close_px = float(candles["c"][-1])
    if open_px <= 0:
        return 0.0
    return abs(close_px - open_px) / open_px * 100.0


def require_live_secrets() -> None:
    missing = [name for name in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE", "WEBHOOK_URL", "WEBHOOK_SECRET") if not env_secret(name)]
    if missing:
        raise RuntimeError("missing required environment variables: " + ",".join(missing))


def strip_internal(scan: dict[str, Any]) -> dict[str, Any]:
    cleaned_results = []
    for row in scan.get("results") or []:
        item = dict(row)
        item.pop("_series", None)
        cleaned_results.append(item)
    out = dict(scan)
    out["results"] = cleaned_results
    out["ready"] = [row for row in cleaned_results if row.get("ready")]
    return out


def load_runtime_config() -> dict[str, Any]:
    from scanner_config import load_config

    return load_config()


def make_evaluator(cfg: dict[str, Any]) -> Any:
    if str(cfg.get("scanner_version") or "V5-D") == "V5-D":
        import v5d

        def _eval(market: dict[str, Any], regime: str) -> dict[str, Any]:
            return v5d.evaluate_symbol_v5d(market, regime, cfg)

        return _eval
    return evaluate_symbol


def signal_fingerprint(row: dict[str, Any]) -> str:
    setup = row.get("setup") or {}
    level = setup.get("confirm_level") or setup.get("tp_near") or setup.get("entry") or 0.0
    try:
        level_key = f"{float(level):.6g}"
    except (TypeError, ValueError):
        level_key = "na"
    return "|".join(
        [
            str(row.get("instId") or ""),
            str(setup.get("side") or ""),
            str(setup.get("mode") or ""),
            level_key,
        ]
    )


def public_scan_summary(scan: dict[str, Any], version: str, started: float) -> dict[str, Any]:
    public = strip_internal(scan)
    watch = [row for row in public["results"] if row.get("watchlist") or row.get("shadow")]
    return {
        "mode": "dry-run",
        "strategy": version,
        "elapsed_sec": round(time.time() - started, 3),
        "scan_elapsed_sec": public["elapsed_sec"],
        "regime": public["regime"],
        "btc_1h_move_pct": public["btc_1h_move_pct"],
        "universe_size": len(public["universe"]),
        "ready_count": len(public["ready"]),
        "watch_count": len(watch),
        "error_count": len(public["errors"]),
        "ready": [
            {
                "instId": row["instId"],
                "status": row.get("status"),
                "setup": row.get("setup"),
            }
            for row in public["ready"]
        ],
        "top_scores": [
            {
                "instId": row.get("instId"),
                "status": row.get("status"),
                "score": (row.get("setup") or {}).get("composite_score"),
                "side": (row.get("setup") or {}).get("side"),
                "mode": (row.get("setup") or {}).get("mode"),
            }
            for row in public["results"][:10]
        ],
    }


def maybe_emit_signal(
    state: dict[str, Any],
    row: dict[str, Any],
    public: dict[str, Any],
    version: str,
    now: int,
    slots_used: int,
    slots_full: bool,
    cooldown_sec: int,
    shadow_cooldown_sec: int | None,
) -> tuple[bool, str]:
    inst_id = row["instId"]
    setup = row.get("setup") or {}
    fingerprint = signal_fingerprint(row)
    last_fp = str((state.get("signal_fingerprints") or {}).get(inst_id) or "")
    if cooldown_active(state.get("signal_cooldowns") or {}, inst_id, now, ttl=cooldown_sec):
        if shadow_cooldown_sec and not cooldown_active(state.get("signal_cooldowns") or {}, inst_id, now, ttl=shadow_cooldown_sec):
            return False, "shadow_cooldown_60m_would_allow"
        return False, "cooldown"
    if last_fp and last_fp == fingerprint:
        return False, "same_opportunity"
    if slots_full:
        return False, "slots_full"
    payload = {
        "strategy": version,
        "event": "NEW_SIGNAL",
        "ts": now,
        "instId": inst_id,
        "regime": public["regime"],
        "setup": setup,
        "indicators": row.get("indicators"),
        "smart_money": row.get("smart_money"),
        "spread_bps": row.get("spread_bps"),
        "volume_usd": row.get("volume_usd"),
        "slots_used": slots_used,
        "stage": "STAGE1_PASS_AWAIT_STAGE2",
    }
    if send_webhook(payload, dry_run=False):
        state.setdefault("signal_cooldowns", {})[inst_id] = now
        state.setdefault("signal_fingerprints", {})[inst_id] = fingerprint
        row["notified"] = True
        return True, "notified"
    return False, "webhook_failed"


def main() -> int:
    parser = argparse.ArgumentParser(description="OKX V5 read-only scanner and position watchdog")
    parser.add_argument("--dry-run", action="store_true", help="Public Top-50 scan only; no private OKX calls and no webhooks")
    parser.add_argument("--version", choices=["V5-C", "V5-D"], help="Override scanner_version from config.json")
    args = parser.parse_args()
    dry_run = bool(args.dry_run)
    if args.version:
        os.environ["SCANNER_VERSION"] = args.version
    cfg = load_runtime_config()
    version = str(cfg.get("scanner_version") or "V5-D")
    started = time.time()
    log(f"Starting OKX {version} scanner dry_run={dry_run}")

    from freshness import acquire_run_lock, mark_run_start, mark_run_success, release_run_lock
    from scanner_config import toggle_live, toggle_shadow
    from tracking import record_scan_candidates, update_followups

    run_meta = mark_run_start()
    if run_meta.get("gap_anomaly"):
        log(
            "SCAN_GAP_ANOMALY last_gap_sec={gap} last_success={prev}".format(
                gap=run_meta.get("last_gap_sec"),
                prev=run_meta.get("last_success_scan_at"),
            )
        )
    else:
        log(
            "Run timing last_success={prev} gap_sec={gap}".format(
                prev=run_meta.get("last_success_scan_at"),
                gap=run_meta.get("last_gap_sec"),
            )
        )

    if not acquire_run_lock():
        log("Skip run because another scanner execution still holds the concurrency lock")
        return 0

    try:
        evaluator = make_evaluator(cfg)
        if dry_run:
            scan = scan_top50(evaluator)
            public = strip_internal(scan)
            try:
                import v5e

                regime_label = v5e.classify_regime(scan.get("btc_h4") or {}, scan.get("btc_h1") or {})
                public["results"] = [v5e.annotate_shadow(row, cfg, regime_label) for row in public["results"]]
                shadow_n = v5e.record_shadow_scan(public["results"], regime_label, unix_ts())
                log(f"V5-E shadow recorded rows={shadow_n} formal_ready={len(public['ready'])}")
            except Exception as exc:
                log(f"V5-E shadow annotation skipped: {type(exc).__name__}")
            summary = public_scan_summary(scan, version, started)
            record_scan_candidates(public["results"], version, unix_ts(), extra={"dry_run": True})
            with open(LAST_SCAN_PATH, "w", encoding="utf-8") as fh:
                json.dump(json_safe({"summary": summary, "scan": public}), fh, ensure_ascii=True, indent=2)
            log(
                "DRY-RUN complete version={version} universe={universe} ready={ready} watch={watch} errors={errors} elapsed={elapsed:.2f}s".format(
                    version=version,
                    universe=summary["universe_size"],
                    ready=summary["ready_count"],
                    watch=summary["watch_count"],
                    errors=summary["error_count"],
                    elapsed=summary["elapsed_sec"],
                )
            )
            print(json.dumps(json_safe(summary), ensure_ascii=True, indent=2))
            if summary["universe_size"] < TOP_N:
                log("Universe smaller than 50 after filters; continuing because market eligibility can vary")
            if summary["error_count"] > 0:
                log("Dry-run completed with per-symbol fetch errors")
                return 1
            limit = 90 if version == "V5-D" else 60
            if summary["scan_elapsed_sec"] >= limit:
                log(f"Scan exceeded {limit} seconds")
                return 1
            mark_run_success()
            return 0

        require_live_secrets()
        state = load_state()
        now = unix_ts()
        state["signal_cooldowns"] = prune_cooldowns(state.get("signal_cooldowns") or {}, now)
        state["alert_cooldowns"] = prune_cooldowns(state.get("alert_cooldowns") or {}, now)
        state.setdefault("signal_fingerprints", {})

        snapshot = fetch_private_snapshot()
        snapshot["strategy"] = version
        log(
            "Account snapshot positions={pos} pending_entries={pend}".format(
                pos=len(snapshot["positions"]),
                pend=len(snapshot["pending_entries"]),
            )
        )
        btc_move = public_btc_move()
        watchdog = run_watchdog(state, snapshot, btc_move, dry_run=False)
        held = {str(pos.get("instId")) for pos in snapshot["positions"]}
        held.update(str(order.get("instId")) for order in snapshot["pending_entries"])
        slots_used = len(snapshot["positions"]) + len(snapshot["pending_entries"])
        slots_full = slots_used >= MAX_SLOTS

        scan_summary: dict[str, Any] | None = None
        emitted = 0
        cooldown_sec = COOLDOWN_SEC
        shadow_cooldown = 3600 if version == "V5-D" and toggle_shadow(cfg, "cooldown_60m") else None
        if version == "V5-D" and toggle_live(cfg, "cooldown_60m"):
            cooldown_sec = 3600

        should_scan = True if version == "V5-D" else (not slots_full)
        if should_scan:
            if slots_full and version == "V5-D":
                log(f"Slots full ({slots_used} >= {MAX_SLOTS}); continuing scan and suppressing new entry signals")
            scan = scan_top50(evaluator)
            public = strip_internal(scan)
            scan_summary = {
                "strategy": version,
                "regime": public["regime"],
                "elapsed_sec": public["elapsed_sec"],
                "ready_count": len(public["ready"]),
                "error_count": len(public["errors"]),
                "slots_used": slots_used,
                "gap_anomaly": bool(run_meta.get("gap_anomaly")),
            }
            from tracking import open_track_symbols

            price_map = {
                str(row.get("instId")): {
                    "last": float(row.get("last") or 0.0),
                    "high": float(row.get("last") or 0.0),
                    "low": float(row.get("last") or 0.0),
                }
                for row in public["results"]
            }
            from tracking import load_index

            candle_paths: dict[str, list[dict[str, float]]] = {}
            gaps: dict[str, str] = {}
            open_items = (load_index().get("open") or {}).values()
            oldest = min((int(item.get("last_path_ts") or item.get("ts") or now) for item in open_items), default=now - 15 * 60)
            track_symbols = set(price_map) | set(open_track_symbols())
            for inst_id in track_symbols:
                path, gap = fetch_completed_1m_path(inst_id, oldest, now)
                if gap:
                    gaps[inst_id] = gap
                elif path and int(path[0]["ts"]) - oldest > 180:
                    gaps[inst_id] = "gap_incomplete_1m_backfill"
                candle_paths[inst_id] = path
            update_followups(price_map, now, candle_paths=candle_paths, gaps=gaps)
            try:
                import v5e

                btc_regime = v5e.classify_regime(scan.get("btc_h4") or {}, scan.get("btc_h1") or {})
                public["results"] = [v5e.annotate_shadow(row, cfg, btc_regime) for row in public["results"]]
                shadow_n = v5e.record_shadow_scan(public["results"], btc_regime, now)
                log(f"V5-E shadow recorded rows={shadow_n} formal_ready={len(public['ready'])}")
            except Exception as exc:
                log(f"V5-E shadow annotation skipped: {type(exc).__name__}")
            for row in public["results"]:
                row["notified"] = False
            for row in public["ready"]:
                inst_id = row["instId"]
                if inst_id in held:
                    row.setdefault("reject_reasons", []).append("already_held")
                    continue
                freshness = row.get("freshness") or {}
                if version == "V5-D" and freshness and not freshness.get("fresh", True):
                    row.setdefault("reject_reasons", []).append("stale_entry_blocked")
                    log(f"Blocked stale entry signal inst={inst_id}")
                    continue
                sent, reason = maybe_emit_signal(
                    state,
                    row,
                    public,
                    version,
                    now,
                    slots_used,
                    slots_full if version == "V5-D" else False,
                    cooldown_sec,
                    shadow_cooldown,
                )
                if sent:
                    emitted += 1
                elif reason == "shadow_cooldown_60m_would_allow":
                    row["shadow_cooldown_60m"] = True
                    log(f"Shadow 60m cooldown would allow inst={inst_id}; formal 120m still active")
            record_scan_candidates(public["results"], version, now, extra={"slots_used": slots_used, "slots_full": slots_full})
        else:
            log(f"Skip Top-50 scan because open_positions + pending_entry_orders = {slots_used} >= {MAX_SLOTS}")

        save_state(state)
        mark_run_success()
        log(
            "Live run complete version={ver} watchdog_positions={pos} pending={pend} signals={sig} elapsed={elapsed:.2f}s".format(
                ver=version,
                pos=watchdog["open_positions"],
                pend=watchdog["pending_entries"],
                sig=emitted,
                elapsed=time.time() - started,
            )
        )
        if scan_summary:
            log("Scan summary " + json.dumps(scan_summary, ensure_ascii=True))
        return 0
    finally:
        release_run_lock()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"Fatal error: {type(exc).__name__}: {exc}")
        sys.exit(1)
