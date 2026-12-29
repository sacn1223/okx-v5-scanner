"""V5-D evaluation: bug fixes applied formally; relaxed filters default to shadow."""

from __future__ import annotations

from typing import Any

import numpy as np

import scanner as sc
from scanner_config import toggle_enabled, toggle_live, toggle_shadow

MIN_SCORE = 65.0
WATCH_SCORE = 60.0
ADX_CHOP = 18.0
ADX_EXTREME_CHOP = 15.0
ADX_WEAK_LOW = 15.0
ADX_WEAK_HIGH = 18.0


def _series(tf: dict[str, Any]) -> dict[str, Any]:
    return tf.get("_series") or {}


def pullback_complete_v5d(m15: dict[str, Any], side: str, rsi_long_min: float, rsi_short_max: float) -> bool:
    series = _series(m15)
    close = series.get("close")
    low = series.get("low")
    high = series.get("high")
    open_ = series.get("open")
    ema20 = series.get("ema20")
    rsi_v = series.get("rsi")
    if close is None or close.size < 8 or ema20 is None:
        return False
    touched = False
    start = max(0, close.size - 6)
    for i in range(start, close.size):
        ema_i = float(ema20[i])
        if ema_i != ema_i:
            continue
        if side == "long" and float(low[i]) <= ema_i * 1.003:
            touched = True
        if side == "short" and float(high[i]) >= ema_i * 0.997:
            touched = True
    ema_now = float(ema20[-1])
    if side == "long":
        recovered = float(close[-1]) >= ema_now and float(close[-1]) > float(open_[-1])
        rsi_ok = sc.last_valid(rsi_v) >= rsi_long_min
        return bool(touched and recovered and rsi_ok)
    recovered = float(close[-1]) <= ema_now and float(close[-1]) < float(open_[-1])
    rsi_ok = sc.last_valid(rsi_v) <= rsi_short_max
    return bool(touched and recovered and rsi_ok)


def failed_retest_v5d(m15: dict[str, Any], side: str, lookback_bars: int) -> dict[str, Any] | None:
    """Original V5-D Mode B detector. Formal control path must keep this behavior."""
    series = _series(m15)
    close = series.get("close")
    high = series.get("high")
    low = series.get("low")
    if close is None or close.size < 20:
        return None
    n = int(close.size)
    max_age = max(2, int(lookback_bars))
    oldest = max(12, n - max_age)
    newest = n - 2
    if side == "long":
        for i in range(oldest, newest + 1):
            prior_high = float(np.max(high[i - 12 : i]))
            if float(close[i]) <= prior_high:
                continue
            retest_slice_low = low[i + 1 : n]
            if retest_slice_low.size == 0:
                continue
            retest_low = float(np.min(retest_slice_low))
            structure_ok = retest_low >= prior_high * 0.992
            retested = retest_low <= prior_high * 1.002
            confirmed = float(close[-1]) > prior_high
            if retested and structure_ok and confirmed:
                return {"level": prior_high, "extreme": retest_low, "breakout_index": i, "age_bars": n - 1 - i}
    else:
        for i in range(oldest, newest + 1):
            prior_low = float(np.min(low[i - 12 : i]))
            if float(close[i]) >= prior_low:
                continue
            retest_slice_high = high[i + 1 : n]
            if retest_slice_high.size == 0:
                continue
            retest_high = float(np.max(retest_slice_high))
            structure_ok = retest_high <= prior_low * 1.008
            retested = retest_high >= prior_low * 0.998
            confirmed = float(close[-1]) < prior_low
            if retested and structure_ok and confirmed:
                return {"level": prior_low, "extreme": retest_high, "breakout_index": i, "age_bars": n - 1 - i}
    return None


def failed_retest_fixed(m15: dict[str, Any], side: str, lookback_bars: int, min_age: int = 2) -> dict[str, Any] | None:
    """Corrected Mode B detector. Shadow/backtest only unless a switch is explicitly live."""
    series = _series(m15)
    close = series.get("close")
    high = series.get("high")
    low = series.get("low")
    if close is None or close.size < 20:
        return None
    n = int(close.size)
    max_age = max(int(min_age), int(lookback_bars))
    seen_events: set[tuple[str, float]] = set()
    # Prefer the most recent valid breakout inside the requested age window.
    for age in range(int(min_age), max_age + 1):
        i = (n - 1) - age
        if i < 12:
            continue
        # Independent retest bars sit strictly between breakout and the confirmation bar.
        if i + 1 > n - 2:
            continue
        if side == "long":
            prior_high = float(np.max(high[i - 12 : i]))
            if float(close[i]) <= prior_high:
                continue
            retest_slice_low = low[i + 1 : n - 1]
            if retest_slice_low.size == 0:
                continue
            retest_low = float(np.min(retest_slice_low))
            structure_ok = retest_low >= prior_high * 0.992
            retested = retest_low <= prior_high * 1.002
            confirmed = float(close[-1]) > prior_high
            event = ("long", round(prior_high, 8))
            if retested and structure_ok and confirmed and event not in seen_events:
                seen_events.add(event)
                return {
                    "level": prior_high,
                    "extreme": retest_low,
                    "breakout_index": i,
                    "age_bars": age,
                    "event_id": f"B-long-{i}-{prior_high:.8g}",
                }
        else:
            prior_low = float(np.min(low[i - 12 : i]))
            if float(close[i]) >= prior_low:
                continue
            retest_slice_high = high[i + 1 : n - 1]
            if retest_slice_high.size == 0:
                continue
            retest_high = float(np.max(retest_slice_high))
            structure_ok = retest_high <= prior_low * 1.008
            retested = retest_high >= prior_low * 0.998
            confirmed = float(close[-1]) < prior_low
            event = ("short", round(prior_low, 8))
            if retested and structure_ok and confirmed and event not in seen_events:
                seen_events.add(event)
                return {
                    "level": prior_low,
                    "extreme": retest_high,
                    "breakout_index": i,
                    "age_bars": age,
                    "event_id": f"B-short-{i}-{prior_low:.8g}",
                }
    return None


def mode_c_setup(h4: dict[str, Any], h1: dict[str, Any], m15: dict[str, Any], side: str) -> bool:
    series = _series(m15)
    close = series.get("close")
    ema20 = series.get("ema20")
    if close is None or ema20 is None or close.size < 3:
        return False
    if side == "long":
        if not (h4["ema20"] > h4["ema50"] and h4["close"] > h4["ema50"]):
            return False
        if h1.get("trend") == "bear":
            return False
        reclaim = float(close[-2]) < float(ema20[-2]) and float(close[-1]) >= float(ema20[-1])
        supports = list(h1.get("support") or []) + list(h4.get("support") or [])
        structure_ok = True
        if supports:
            structure_ok = float(m15["close"]) >= min(supports) * 0.997
        rsi_recover = (h1.get("rsi") or 50) >= 40 and (m15.get("rsi") or 50) >= (m15.get("rsi_prev") or 0)
        macd_recover = (h1.get("macd_hist") or 0) >= (h1.get("macd_hist_prev") or 0)
        return bool(reclaim and structure_ok and (rsi_recover or macd_recover))
    if not (h4["ema20"] < h4["ema50"] and h4["close"] < h4["ema50"]):
        return False
    if h1.get("trend") == "bull":
        return False
    reclaim = float(close[-2]) > float(ema20[-2]) and float(close[-1]) <= float(ema20[-1])
    resistances = list(h1.get("resistance") or []) + list(h4.get("resistance") or [])
    structure_ok = True
    if resistances:
        structure_ok = float(m15["close"]) <= max(resistances) * 1.003
    rsi_recover = (h1.get("rsi") or 50) <= 60 and (m15.get("rsi") or 50) <= (m15.get("rsi_prev") or 100)
    macd_recover = (h1.get("macd_hist") or 0) <= (h1.get("macd_hist_prev") or 0)
    return bool(reclaim and structure_ok and (rsi_recover or macd_recover))


def anti_chase_distance(side: str, last: float, ref: float, atr1h: float) -> float:
    if atr1h <= 0 or ref != ref:
        return 0.0
    if side == "long":
        return max(0.0, last - ref) / atr1h
    return max(0.0, ref - last) / atr1h


def anti_chase_grade(distance: float) -> str:
    if distance > 1.5:
        return "forbid"
    if distance > 1.2:
        return "wait"
    if distance > 0.8:
        return "penalty"
    return "normal"


def confirmation_broken(side: str, last: float, confirm_level: float) -> bool:
    if confirm_level != confirm_level or confirm_level <= 0:
        return False
    if side == "long":
        return last < confirm_level
    return last > confirm_level


def rsi_momentum_ok(side: str, h1: dict[str, Any], m15: dict[str, Any], relaxed: bool) -> bool:
    rsi1 = float(h1.get("rsi") or 50.0)
    rsi15 = float(m15.get("rsi") or 50.0)
    adx1 = float(h1.get("adx") or 0.0)
    if side == "long":
        lo, hi = (40.0, 72.0) if relaxed else (42.0, 68.0)
        pull = 40.0 if relaxed else 42.0
        in_band = lo <= rsi1 <= hi and rsi15 >= pull
        strong_ok = adx1 >= 25 and h1.get("trend") == "bull" and rsi1 >= lo and rsi15 >= pull
        return bool(in_band or strong_ok)
    lo, hi = (28.0, 60.0) if relaxed else (32.0, 58.0)
    pull = 60.0 if relaxed else 58.0
    in_band = lo <= rsi1 <= hi and rsi15 <= pull
    strong_ok = adx1 >= 25 and h1.get("trend") == "bear" and rsi1 <= hi and rsi15 <= pull
    return bool(in_band or strong_ok)


def score_candidate_v5d(
    side: str,
    mode: str,
    h4: dict[str, Any],
    h1: dict[str, Any],
    m15: dict[str, Any],
    sm: dict[str, Any],
    regime: str,
    rr_near: float,
    rr_main: float,
    chase_grade: str,
    rsi_relaxed: bool,
) -> dict[str, Any]:
    raw = 0.0
    reasons: list[str] = []
    breakdown: dict[str, float] = {}

    aligned = (side == "long" and h4["trend"] == "bull" and h1["trend"] == "bull") or (
        side == "short" and h4["trend"] == "bear" and h1["trend"] == "bear"
    )
    if aligned:
        breakdown["trend"] = 18.0
        reasons.append("4H/1H trend aligned")
    elif (side == "long" and h4["trend"] == "bull") or (side == "short" and h4["trend"] == "bear"):
        breakdown["trend"] = 10.0
        reasons.append("4H trend aligned")
    else:
        breakdown["trend"] = 0.0

    if mode == "A":
        breakdown["mode"] = 14.0
        reasons.append("Mode A pullback completion")
    elif mode == "B":
        breakdown["mode"] = 13.0
        reasons.append("Mode B failed retest")
    else:
        breakdown["mode"] = 10.0
        reasons.append("Mode C early pullback watch")

    adx1 = float(h1.get("adx") or 0.0)
    if adx1 >= 25:
        breakdown["adx"] = 10.0
        reasons.append("1H ADX strong")
    elif adx1 >= 18:
        breakdown["adx"] = 7.0
    elif adx1 >= 15:
        breakdown["adx"] = 3.0
        reasons.append("1H ADX weak watch")
    else:
        breakdown["adx"] = 0.0
        reasons.append("1H ADX chop")

    momentum = 0.0
    if rsi_momentum_ok(side, h1, m15, rsi_relaxed):
        momentum += 5.0
    else:
        momentum += 2.0
    hist = float(h1.get("macd_hist") or 0.0)
    hist_prev = float(h1.get("macd_hist_prev") or 0.0)
    macd_aligned = (side == "long" and hist >= hist_prev) or (side == "short" and hist <= hist_prev)
    if macd_aligned:
        momentum += 3.0
    if (side == "long" and h1.get("rsi_div") == "bullish") or (side == "short" and h1.get("rsi_div") == "bearish"):
        momentum += 2.0
        reasons.append("1H RSI divergence supportive")
    elif (side == "long" and h1.get("rsi_div") == "bearish") or (side == "short" and h1.get("rsi_div") == "bullish"):
        momentum -= 2.0
    breakdown["momentum"] = float(max(-2.0, min(10.0, momentum)))

    loc = 0.0
    vol_ratio = float(h1.get("vol_ratio") or 1.0)
    if vol_ratio >= 1.2:
        loc += 4.0
    elif vol_ratio >= 0.9:
        loc += 2.0
    vwap = h1.get("vwap")
    if vwap == vwap:
        if (side == "long" and h1["close"] >= vwap) or (side == "short" and h1["close"] <= vwap):
            loc += 3.0
    if h1.get("bb_expansion"):
        loc += 3.0
    elif not h1.get("bb_squeeze"):
        loc += 1.0
    sweep = h1.get("sweep") or {}
    if (side == "long" and sweep.get("swept_low")) or (side == "short" and sweep.get("swept_high")):
        loc += 3.0
        reasons.append("liquidity sweep")
    breakdown["location"] = float(min(10.0, loc))

    sm_score = 0.0
    missing = list(sm.get("missing") or [])
    acct = sm.get("top_acct_ls")
    pos = sm.get("top_pos_ls")
    delta = sm.get("taker_delta")
    if acct is None or pos is None:
        reasons.append("smart_money_ratio_missing")
    else:
        if side == "long" and acct >= 1.0 and pos >= 1.0:
            sm_score += 6.0
        elif side == "short" and acct <= 1.0 and pos <= 1.0:
            sm_score += 6.0
        elif (side == "long" and (acct >= 1.0 or pos >= 1.0)) or (side == "short" and (acct <= 1.0 or pos <= 1.0)):
            sm_score += 3.0
    if delta is None:
        reasons.append("taker_delta_missing")
    elif (side == "long" and delta > 0.04) or (side == "short" and delta < -0.04):
        sm_score += 4.0
    oi_contracts = sm.get("oi_change_contracts")
    price_change = sm.get("price_change_1h")
    if oi_contracts is None:
        reasons.append("oi_missing")
    elif oi_contracts > 0.01 and price_change is not None:
        if (side == "long" and price_change > 0) or (side == "short" and price_change < 0):
            sm_score += 3.0
    funding_8h = sm.get("funding_8h")
    if funding_8h is None:
        reasons.append("funding_missing")
    elif side == "long" and funding_8h > 0.0008:
        sm_score -= 3.0
        reasons.append("funding extreme long")
    elif side == "short" and funding_8h < -0.0008:
        sm_score -= 3.0
        reasons.append("funding extreme short")
    elif abs(funding_8h) <= 0.0003:
        sm_score += 1.0
    if missing:
        reasons.append("api_missing_not_supportive")
    breakdown["smart_money"] = float(sm_score)

    rr_score = 0.0
    if rr_near >= 1.0:
        rr_score += 4.0
    elif rr_near >= 0.85:
        rr_score += 2.0
    if rr_main >= 2.5:
        rr_score += 4.0
    elif rr_main >= 2.0:
        rr_score += 3.0
    breakdown["rr"] = rr_score

    regime_score = 0.0
    if (regime == "bullish" and side == "long") or (regime == "bearish" and side == "short"):
        regime_score = 2.0
    elif (regime == "bullish_4h_pullback" and side == "long") or (regime == "bearish_4h_bounce" and side == "short"):
        regime_score = 1.0
    elif (regime in {"bullish", "bullish_4h_pullback"} and side == "short") or (
        regime in {"bearish", "bearish_4h_bounce"} and side == "long"
    ):
        regime_score = -3.0
    breakdown["regime"] = regime_score

    if chase_grade == "penalty":
        breakdown["anti_chase"] = -5.0
        reasons.append("anti_chase_penalty")
    else:
        breakdown["anti_chase"] = 0.0

    raw = float(sum(breakdown.values()))
    display = float(max(0.0, min(100.0, raw)))
    if display >= 85:
        tier = "HIGH_PRIORITY"
    elif display >= 75:
        tier = "PRIORITY_REVIEW"
    elif display >= 65:
        tier = "STANDARD_REVIEW"
    elif display >= 60:
        tier = "WATCHLIST"
    else:
        tier = "STATS_ONLY"
    return {
        "composite_score_raw": round(raw, 2),
        "composite_score": round(display, 2),
        "conviction": tier,
        "reasons": reasons,
        "score_breakdown": {k: round(v, 2) for k, v in breakdown.items()},
        "score_note": "Score measures setup completeness, not win probability.",
    }


def formal_rr_ok(rr_near: float, rr_main: float, score: float) -> bool:
    return (rr_near >= 1.0 and rr_main >= 2.0 and score >= 65.0) or (
        rr_near >= 0.85 and rr_main >= 2.5 and score >= 70.0
    )


def observe_rr_ok(rr_near: float, rr_main: float) -> bool:
    return rr_near >= 0.9 and rr_main >= 2.0


def cost_adjusted_rr_v5d(entry: float, stop: float, target: float, funding_8h: float | None, side: str) -> float:
    base = sc.cost_adjusted_rr(entry, stop, target)
    if funding_8h is None or entry <= 0:
        return base
    against = (side == "long" and funding_8h > 0) or (side == "short" and funding_8h < 0)
    if not against:
        return base
    risk = abs(entry - stop)
    reward = abs(target - entry)
    trade_cost = entry * (sc.MAKER_FEE + sc.TAKER_FEE + sc.SLIPPAGE)
    funding_cost = entry * abs(funding_8h)
    denom = risk + trade_cost + funding_cost
    if denom <= 0:
        return 0.0
    return (reward - trade_cost - funding_cost) / denom


def build_stop(side: str, mode: str, entry: float, atr1h: float, m15: dict[str, Any], retest: dict[str, Any] | None) -> float:
    series = _series(m15)
    if mode == "B" and retest:
        if side == "long":
            stop = min(float(retest["extreme"]), entry - 0.8 * atr1h)
            if stop >= entry:
                stop = entry - 0.9 * atr1h
            return float(stop)
        stop = max(float(retest["extreme"]), entry + 0.8 * atr1h)
        if stop <= entry:
            stop = entry + 0.9 * atr1h
        return float(stop)
    if side == "long":
        swing = float(np.min(series["low"][-8:]))
        stop = min(swing, entry - 1.0 * atr1h)
        if stop >= entry:
            stop = entry - 1.0 * atr1h
        return float(stop)
    swing = float(np.max(series["high"][-8:]))
    stop = max(swing, entry + 1.0 * atr1h)
    if stop <= entry:
        stop = entry + 1.0 * atr1h
    return float(stop)


def evaluate_plans_for_side(
    side: str,
    last: float,
    h4: dict[str, Any],
    h1: dict[str, Any],
    m15: dict[str, Any],
    sm: dict[str, Any],
    regime: str,
    cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    atr1h = float(h1["atr"])
    rsi_formal_relaxed = toggle_live(cfg, "rsi_relaxed")
    rsi_shadow_relaxed = toggle_shadow(cfg, "rsi_relaxed")
    rsi_long_min = 40.0 if rsi_formal_relaxed else 42.0
    rsi_short_max = 60.0 if rsi_formal_relaxed else 58.0
    retest_live = toggle_live(cfg, "retest_bars_2_6")
    retest_shadow = toggle_shadow(cfg, "retest_bars_2_6")
    formal_lookback = 6 if retest_live else 2
    plans: list[dict[str, Any]] = []

    def add_plan(mode: str, retest: dict[str, Any] | None, shadow: bool, rsi_relaxed: bool) -> None:
        entry = last
        stop = build_stop(side, mode, entry, atr1h, m15, retest)
        near, main = sc.build_targets(side, entry, stop, h1, h4)
        if mode == "B" and retest:
            ref = float(retest["level"])
            confirm_level = float(retest["level"])
        else:
            ref = float(m15["ema20"])
            confirm_level = float(m15["ema20"])
        distance = anti_chase_distance(side, last, ref, atr1h)
        grade = anti_chase_grade(distance)
        broken = confirmation_broken(side, last, confirm_level)
        rr_near = cost_adjusted_rr_v5d(entry, stop, near, sm.get("funding_8h"), side)
        rr_main = cost_adjusted_rr_v5d(entry, stop, main, sm.get("funding_8h"), side)
        scored = score_candidate_v5d(
            side, mode, h4, h1, m15, sm, regime, rr_near, rr_main, grade, rsi_relaxed
        )
        reject: list[str] = []
        if broken:
            reject.append("confirmation_broken_reconfirm_required")
        if grade == "forbid":
            reject.append("anti_chase_forbid")
        elif grade == "wait":
            reject.append("anti_chase_wait_pullback")
        rr_formal = formal_rr_ok(rr_near, rr_main, scored["composite_score"])
        rr_observe = observe_rr_ok(rr_near, rr_main)
        if not rr_formal:
            reject.append("formal_rr_fail")
        if scored["composite_score"] < MIN_SCORE:
            reject.append("score_below_65")
        packed = {
            "mode": mode,
            "side": side,
            "entry": entry,
            "stop": stop,
            "tp_near": near,
            "tp_main": main,
            "confirm_level": confirm_level,
            "anti_chase_distance": round(distance, 4),
            "anti_chase_grade": grade,
            "rr_near": round(rr_near, 3),
            "rr_main": round(rr_main, 3),
            "rr_ok": rr_formal,
            "rr_observe_ok": rr_observe,
            "shadow": shadow,
            **scored,
            "reject_reasons": reject,
        }
        packed["qualified_formal"] = (
            (not shadow)
            and (not broken)
            and grade in {"normal", "penalty"}
            and rr_formal
            and scored["composite_score"] >= MIN_SCORE
        )
        plans.append(packed)

    mode_a = False
    if side == "long":
        mode_a = h4["trend"] == "bull" and h1["trend"] == "bull" and pullback_complete_v5d(m15, "long", rsi_long_min, rsi_short_max)
    else:
        mode_a = h4["trend"] == "bear" and h1["trend"] == "bear" and pullback_complete_v5d(m15, "short", rsi_long_min, rsi_short_max)
    if mode_a:
        add_plan("A", None, False, rsi_formal_relaxed)
    elif rsi_shadow_relaxed:
        shadow_a = False
        if side == "long":
            shadow_a = h4["trend"] == "bull" and h1["trend"] == "bull" and pullback_complete_v5d(m15, "long", 40.0, 60.0)
        else:
            shadow_a = h4["trend"] == "bear" and h1["trend"] == "bear" and pullback_complete_v5d(m15, "short", 40.0, 60.0)
        if shadow_a:
            add_plan("A", None, True, True)

    mode_b_ok = (side == "long" and h4["trend"] == "bull" and h1["close"] > h1["ema50"]) or (
        side == "short" and h4["trend"] == "bear" and h1["close"] < h1["ema50"]
    )
    if mode_b_ok:
        retest = failed_retest_v5d(m15, side, formal_lookback)
        if retest:
            add_plan("B", retest, False, rsi_formal_relaxed)
        if retest_shadow:
            wide = failed_retest_v5d(m15, side, 6)
            if wide and (not retest or wide.get("age_bars") != retest.get("age_bars")):
                add_plan("B", wide, True, rsi_formal_relaxed)

    if toggle_enabled(cfg, "mode_c") and mode_c_setup(h4, h1, m15, side):
        add_plan("C", None, not toggle_live(cfg, "mode_c"), rsi_formal_relaxed)
    return plans


def select_best_plan(plans: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    qualified = [p for p in plans if p.get("qualified_formal")]
    pool = qualified or [p for p in plans if not p.get("shadow")] or plans
    if not pool:
        return None, plans
    best = sorted(
        pool,
        key=lambda p: (
            1 if p.get("qualified_formal") else 0,
            float(p.get("composite_score_raw") or 0.0),
            float(p.get("rr_main") or 0.0),
        ),
        reverse=True,
    )[0]
    return best, plans


def evaluate_symbol_v5d(market: dict[str, Any], regime: str, cfg: dict[str, Any]) -> dict[str, Any]:
    inst_id = market["instId"]
    h4_raw = sc.fetch_candles(inst_id, "4H", 120)
    h1_raw = sc.fetch_candles(inst_id, "1H", 168)
    m15_raw = sc.fetch_candles(inst_id, "15m", 192)
    h4 = sc.analyze_tf(h4_raw, 6, bar_ms=4 * 60 * 60 * 1000)
    h1 = sc.analyze_tf(h1_raw, 24, bar_ms=60 * 60 * 1000)
    m15 = sc.analyze_tf(m15_raw, 96, bar_ms=15 * 60 * 1000)
    sm = sc.fetch_smart_money_v5d(inst_id, h1_raw)
    freshness = sc.assess_symbol_freshness(m15_raw, h1_raw, market)
    result: dict[str, Any] = {
        "instId": inst_id,
        "last": market["last"],
        "spread_bps": round(market["spread_bps"], 3),
        "volume_usd": round(market["volume_usd"], 2),
        "ready": False,
        "shadow": False,
        "watchlist": False,
        "status": "NO_SETUP",
        "regime": regime,
        "freshness": freshness,
        "smart_money": {k: (None if v is None or (isinstance(v, float) and v != v) else v) for k, v in sm.items() if k != "missing"},
        "reject_reasons": [],
    }
    result["smart_money"]["missing"] = sm.get("missing") or []
    if not (h4.get("ok") and h1.get("ok") and m15.get("ok")):
        result["status"] = "INSUFFICIENT_BARS"
        result["reject_reasons"] = ["insufficient_bars"]
        return result

    m15_series = m15.get("_series") or {}
    rsi_series = m15_series.get("rsi")
    if rsi_series is not None and getattr(rsi_series, "size", 0) > 1:
        m15["rsi_prev"] = float(rsi_series[-2]) if rsi_series[-2] == rsi_series[-2] else m15.get("rsi")

    chop = bool(h1["adx"] < ADX_CHOP)
    squeeze_chop = bool(chop and h1.get("bb_squeeze"))
    extreme_chop = bool(h1["adx"] < ADX_EXTREME_CHOP or squeeze_chop)
    weak_adx = bool(ADX_WEAK_LOW <= h1["adx"] < ADX_WEAK_HIGH)
    result["indicators"] = {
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
        "weak_adx": weak_adx,
    }

    last = float(market["last"])
    plans: list[dict[str, Any]] = []
    for side in ("long", "short"):
        plans.extend(evaluate_plans_for_side(side, last, h4, h1, m15, sm, regime, cfg))

    best, all_plans = select_best_plan(plans)
    result["plans"] = [
        {
            "mode": p.get("mode"),
            "side": p.get("side"),
            "score": p.get("composite_score"),
            "score_raw": p.get("composite_score_raw"),
            "rr_near": p.get("rr_near"),
            "rr_main": p.get("rr_main"),
            "qualified_formal": p.get("qualified_formal"),
            "shadow": p.get("shadow"),
            "reject_reasons": p.get("reject_reasons"),
            "anti_chase_grade": p.get("anti_chase_grade"),
        }
        for p in all_plans
    ]
    if not best:
        result["status"] = "NO_SETUP"
        result["reject_reasons"] = ["no_setup"]
        return result

    against = sc.smart_money_against(best["side"], {
        "top_acct_ls": sm.get("top_acct_ls"),
        "top_pos_ls": sm.get("top_pos_ls"),
        "taker_delta": sm.get("taker_delta"),
    })
    reject = list(best.get("reject_reasons") or [])
    formal_chop_block = extreme_chop
    if toggle_live(cfg, "bb_squeeze_watch") and squeeze_chop and h1["adx"] >= ADX_EXTREME_CHOP:
        formal_chop_block = False
    if toggle_live(cfg, "adx_weak_observe") and weak_adx and not squeeze_chop:
        formal_chop_block = False

    ready = bool(best.get("qualified_formal") and not formal_chop_block and not against and freshness.get("fresh"))
    watchlist = bool(
        (not ready)
        and best.get("composite_score", 0) >= WATCH_SCORE
        and best.get("composite_score", 0) < MIN_SCORE
    )
    shadow = bool(best.get("shadow"))
    if toggle_shadow(cfg, "rr_observe_tier") and (not best.get("rr_ok")) and best.get("rr_observe_ok") and best.get("composite_score", 0) >= MIN_SCORE:
        shadow = True
        watchlist = True
        reject.append("rr_observe_tier")
    if toggle_shadow(cfg, "adx_weak_observe") and weak_adx:
        reject.append("adx_weak_observe")
        if not ready:
            shadow = True
    if toggle_shadow(cfg, "bb_squeeze_watch") and squeeze_chop:
        reject.append("bb_squeeze_watch")
        if h1.get("bb_expansion") or (h1.get("vol_ratio") or 0) >= 1.2:
            reject.append("bb_squeeze_release_recheck")
        shadow = True if not ready else shadow
    if not freshness.get("fresh"):
        reject.append("stale_market_data")
        ready = False
    if formal_chop_block:
        reject.append("extreme_chop")
    if against:
        reject.append("smart_money_against")
    if best.get("composite_score", 0) < MIN_SCORE:
        reject.append("low_score")

    status = "READY" if ready else "FILTERED"
    if not best.get("rr_ok") and not watchlist:
        status = "RR_FAIL"
    elif formal_chop_block:
        status = "EXTREME_CHOP"
    elif against:
        status = "SMART_MONEY_AGAINST"
    elif best.get("composite_score", 0) < MIN_SCORE:
        status = "WATCHLIST" if watchlist else "LOW_SCORE"
    elif shadow and not ready:
        status = "SHADOW"
    elif not freshness.get("fresh"):
        status = "STALE_DATA"

    result.update(
        {
            "setup": best,
            "smart_money_against": against,
            "ready": ready,
            "shadow": shadow and not ready,
            "watchlist": watchlist or (shadow and not ready),
            "status": status,
            "reject_reasons": sorted(set(reject)),
        }
    )
    # Shadow-only corrected Mode B observation. Does not change formal ready/setup.
    result["v5e_fixed_retest"] = {
        side: {
            "formal_2_3": failed_retest_fixed(m15, side, 3, min_age=2),
            "observe_2_6": failed_retest_fixed(m15, side, 6, min_age=2),
        }
        for side in ("long", "short")
    }
    return result


def evaluate_from_frames(
    market: dict[str, Any],
    regime: str,
    cfg: dict[str, Any],
    h4: dict[str, Any],
    h1: dict[str, Any],
    m15: dict[str, Any],
    sm: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Offline/backtest path using already-analyzed frames. Marks SM missing."""
    sm = sm or {"missing": ["offline_smart_money_unavailable"]}
    last = float(market["last"])
    plans: list[dict[str, Any]] = []
    if not (h4.get("ok") and h1.get("ok") and m15.get("ok")):
        return {"instId": market.get("instId"), "ready": False, "status": "INSUFFICIENT_BARS", "setup": None, "plans": []}
    for side in ("long", "short"):
        plans.extend(evaluate_plans_for_side(side, last, h4, h1, m15, sm, regime, cfg))
    best, all_plans = select_best_plan(plans)
    if not best:
        return {"instId": market.get("instId"), "ready": False, "status": "NO_SETUP", "setup": None, "plans": all_plans}
    chop = bool(h1["adx"] < ADX_CHOP)
    squeeze_chop = bool(chop and h1.get("bb_squeeze"))
    extreme_chop = bool(h1["adx"] < ADX_EXTREME_CHOP or squeeze_chop)
    weak_adx = bool(ADX_WEAK_LOW <= float(h1["adx"]) < ADX_WEAK_HIGH)
    formal_chop_block = extreme_chop
    if toggle_live(cfg, "bb_squeeze_watch") and squeeze_chop and float(h1["adx"]) >= ADX_EXTREME_CHOP:
        formal_chop_block = False
    if toggle_live(cfg, "adx_weak_observe") and weak_adx and not squeeze_chop:
        formal_chop_block = False
    ready = bool(best.get("qualified_formal") and not formal_chop_block)
    shadow = bool(best.get("shadow")) and not ready
    if toggle_shadow(cfg, "rr_observe_tier") and (not best.get("rr_ok")) and best.get("rr_observe_ok") and best.get("composite_score", 0) >= MIN_SCORE:
        shadow = True
    if toggle_live(cfg, "rr_observe_tier") and (not ready) and best.get("rr_observe_ok") and best.get("composite_score", 0) >= MIN_SCORE and not formal_chop_block:
        ready = True
        shadow = False
    return {
        "instId": market.get("instId"),
        "ready": ready,
        "shadow": shadow,
        "status": "READY" if ready else "FILTERED",
        "setup": best,
        "plans": all_plans,
        "regime": regime,
    }
