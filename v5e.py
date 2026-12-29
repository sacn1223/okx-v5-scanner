"""V5-E test modules. All features default to shadow/disabled and never auto-promote."""

from __future__ import annotations

from typing import Any

import numpy as np

import scanner as sc
import v5d

V5E_FEATURES = (
    "waiting_entry",
    "scoring_g2",
    "scoring_g3",
    "scoring_g4",
    "regime",
    "exit_b",
    "exit_c",
    "exit_d",
    "risk_sim",
    "stage2_tracking",
)

SCORE_BANDS = (
    (85.0, "TOP_PRIORITY"),
    (75.0, "PRIORITY_REVIEW"),
    (65.0, "STANDARD_REVIEW"),
    (60.0, "WATCHLIST"),
    (0.0, "STATS_ONLY"),
)


def v5e_mode(cfg: dict[str, Any], name: str) -> str:
    item = ((cfg.get("v5e") or {}).get(name) or {})
    if not item or item.get("enabled") is False or str(item.get("apply") or "disabled") == "disabled":
        return "disabled"
    apply = str(item.get("apply") or "shadow").lower()
    return "live" if apply == "live" else "shadow"


def score_band(score: float, poor_entry: bool = False) -> str:
    if score >= 65.0 and poor_entry:
        return "WAITING_ENTRY"
    for threshold, name in SCORE_BANDS:
        if score >= threshold:
            return name
    return "STATS_ONLY"


def _ema_slope(series: dict[str, Any] | None, key: str = "ema20", lookback: int = 3) -> float | None:
    if not series:
        return None
    arr = series.get(key)
    if arr is None or getattr(arr, "size", 0) <= lookback:
        return None
    now = float(arr[-1])
    prev = float(arr[-1 - lookback])
    if now != now or prev != prev or prev == 0:
        return None
    return (now - prev) / abs(prev)


def classify_regime(
    btc_h4: dict[str, Any],
    btc_h1: dict[str, Any],
    breadth: float | None = None,
    atr_percentile: float | None = None,
) -> str:
    """Point-in-time regime from closed BTC 4H/1H bars only."""
    if not btc_h4.get("ok") or not btc_h1.get("ok"):
        return "unknown"
    atr = float(btc_h1.get("atr") or 0.0)
    close = float(btc_h1.get("close") or 0.0)
    atr_pct = (atr / close) if close else 0.0
    adx = float(btc_h1.get("adx") or 0.0)
    bb_width = float(btc_h1.get("bb_width") or 0.0)
    vol_ratio = float(btc_h1.get("vol_ratio") or 1.0)
    slope4 = _ema_slope(btc_h4.get("_series"), "ema20", 2)
    slope1 = _ema_slope(btc_h1.get("_series"), "ema20", 3)
    bull = btc_h4.get("trend") == "bull" and btc_h1.get("trend") == "bull"
    bear = btc_h4.get("trend") == "bear" and btc_h1.get("trend") == "bear"
    high_vol = atr_pct >= 0.025 or (btc_h1.get("bb_expansion") and atr_pct >= 0.018)
    if atr_percentile is not None and atr_percentile >= 0.9 and (vol_ratio >= 1.4 or bb_width >= 0.06):
        high_vol = True
    if high_vol:
        return "high_vol_anomaly"
    slope_up = (slope4 is None or slope4 > 0) and (slope1 is None or slope1 > 0)
    slope_dn = (slope4 is None or slope4 < 0) and (slope1 is None or slope1 < 0)
    breadth_bull = breadth is None or breadth >= 0.55
    breadth_bear = breadth is None or breadth <= 0.45
    if bull and adx >= 25 and slope_up and breadth_bull:
        return "strong_bull"
    if bear and adx >= 25 and slope_dn and breadth_bear:
        return "strong_bear"
    if bull:
        return "bull"
    if bear:
        return "bear"
    return "range"


def regime_allows_mode(regime: str, mode: str, side: str) -> tuple[bool, str]:
    if regime == "high_vol_anomaly":
        return False, "abnormal_pause_new_entries"
    if regime in {"strong_bull", "strong_bear"}:
        wanted = "long" if regime == "strong_bull" else "short"
        if side != wanted:
            return False, "strong_trend_against_side"
        if mode not in {"A", "B"}:
            return False, "strong_trend_requires_pullback_or_retest"
        return True, "strong_trend_pullback_or_retest"
    if regime in {"bull", "bear"}:
        return True, "normal_trend_v5d"
    if regime == "range":
        if mode == "C":
            return False, "range_needs_extra_confirmation"
        return True, "range_extra_confirmation"
    return True, "unknown_regime_passthrough"


def score_v5e(
    group: int,
    side: str,
    mode: str,
    h4: dict[str, Any],
    h1: dict[str, Any],
    m15: dict[str, Any],
    sm: dict[str, Any],
    rr_near: float,
    rr_main: float,
    chase_grade: str,
) -> dict[str, Any]:
    tech = 0.0
    reasons: list[str] = []
    missing: list[str] = list(sm.get("missing") or [])
    reject: list[str] = []
    if (side == "long" and h4.get("trend") == "bull") or (side == "short" and h4.get("trend") == "bear"):
        tech += 12
        reasons.append("4H trend")
    if (side == "long" and h1.get("trend") == "bull") or (side == "short" and h1.get("trend") == "bear"):
        tech += 10
        reasons.append("1H trend")
    tech += 10 if mode in {"A", "B"} else 6
    adx = float(h1.get("adx") or 0.0)
    tech += 8 if adx >= 25 else (5 if adx >= 18 else 0)
    # Momentum cluster capped to avoid EMA/MACD/RSI triple counting.
    mom = 0.0
    rsi = float(h1.get("rsi") or 50)
    if (side == "long" and 42 <= rsi <= 68) or (side == "short" and 32 <= rsi <= 58):
        mom += 4
    hist = float(h1.get("macd_hist") or 0)
    prev = float(h1.get("macd_hist_prev") or 0)
    if (side == "long" and hist >= prev) or (side == "short" and hist <= prev):
        mom += 3
    ema20 = h1.get("ema20")
    close = h1.get("close")
    if ema20 and close and ((side == "long" and close >= ema20) or (side == "short" and close <= ema20)):
        mom += 2
    tech += min(6.0, mom)
    if float(h1.get("vol_ratio") or 1) >= 1.1:
        tech += 4
    if h1.get("sweep"):
        tech += 3
    tech_max = 53.0

    flow = 0.0
    flow_max = 20.0
    flow_available = False
    if group in {3, 4}:
        if sm.get("top_acct_ls") is None:
            missing.append("top_acct_ls")
        else:
            flow_available = True
            if (side == "long" and sm["top_acct_ls"] >= 1) or (side == "short" and sm["top_acct_ls"] <= 1):
                flow += 5
        if sm.get("taker_delta") is None:
            missing.append("taker_delta")
        else:
            flow_available = True
            if (side == "long" and sm["taker_delta"] > 0) or (side == "short" and sm["taker_delta"] < 0):
                flow += 5
        if sm.get("oi_change_contracts") is None:
            missing.append("oi")
        elif sm.get("funding_8h") is None:
            missing.append("funding")
        else:
            flow_available = True
            oi = float(sm.get("oi_change_contracts") or 0.0)
            px = sm.get("price_change_1h")
            if oi > 0.01 and px is not None and ((side == "long" and px > 0) or (side == "short" and px < 0)):
                flow += 4
        # Missing whale history is not filled with a BTC-direction placeholder.
    elif group == 2:
        flow_max = 0.0

    risk = 0.0
    risk_max = 27.0
    if chase_grade == "normal":
        risk += 8
    elif chase_grade == "penalty":
        risk += 3
    elif chase_grade in {"wait", "forbid"}:
        reject.append("poor_entry_chase")
    if rr_near >= 1.0:
        risk += 7
    elif rr_near >= 0.85:
        risk += 3
    else:
        reject.append("rr_near_below_1")
    if rr_main >= 2.0:
        risk += 7
    risk += 5  # spread/liquidity assumed acceptable after universe filters

    confirm = True
    veto = False
    if group == 4:
        raw = tech + risk
        theoretical = tech_max + risk_max
        if not flow_available:
            confirm = False
            reject.append("whale_history_missing_no_confirmation")
        else:
            confirm = flow >= 8
            if sm.get("top_acct_ls") is not None and sm.get("taker_delta") is not None:
                if side == "long" and sm["top_acct_ls"] < 0.92 and sm["taker_delta"] < -0.08:
                    veto = True
                if side == "short" and sm["top_acct_ls"] > 1.08 and sm["taker_delta"] > 0.08:
                    veto = True
            if veto:
                reject.append("flow_opposite_veto")
            if not confirm:
                reject.append("flow_confirmation_missing")
    elif group == 2:
        raw = tech + risk
        theoretical = tech_max + risk_max
    else:
        raw = tech + flow + risk
        theoretical = tech_max + flow_max + risk_max
        if group == 3 and not flow_available:
            reject.append("whale_history_missing_not_bullish")

    missing_unique = sorted(set(missing))
    completeness = 1.0 if group == 2 else max(0.0, 1.0 - (len(missing_unique) / 6.0))
    display = max(0.0, min(100.0, raw))
    poor_entry = chase_grade in {"wait", "forbid"} or rr_near < 1.0
    band = score_band(display, poor_entry=poor_entry and display >= 65.0)
    can_formal = display >= 65 and confirm and not veto and completeness >= 0.5 and not poor_entry
    if display < 65:
        reject.append("score_below_formal")
    return {
        "group": group,
        "score": round(display, 2),
        "score_raw": round(raw, 2),
        "theoretical_max": theoretical,
        "modules": {"technical": round(tech, 2), "flow": round(flow, 2), "risk": round(risk, 2)},
        "missing": missing_unique,
        "completeness": round(completeness, 3),
        "can_reach_formal": can_formal,
        "formal_threshold_reachable": theoretical >= 65.0,
        "flow_confirm": confirm,
        "flow_veto": veto,
        "band": band,
        "reasons": reasons,
        "reject_reasons": reject,
        "note": "Score is condition completeness, not win probability. Missing flow is not bullish.",
    }


def waiting_entry_decision(
    setup: dict[str, Any],
    last: float,
    atr1h: float,
    age_sec: int,
    max_wait_sec: int = 1800,
    h4: dict[str, Any] | None = None,
    h1: dict[str, Any] | None = None,
    m15: dict[str, Any] | None = None,
    funding_8h: float | None = None,
    fresh: bool = True,
    vol_ratio: float | None = None,
) -> dict[str, Any]:
    side = str(setup.get("side") or "")
    stop = float(setup.get("stop") or 0)
    tp1 = float(setup.get("tp_near") or 0)
    tp2 = float(setup.get("tp_main") or 0)
    confirm = float(setup.get("confirm_level") or setup.get("entry") or last)
    event_id = setup.get("event_id") or setup.get("confirm_level")
    reasons: list[str] = []
    if not fresh:
        reasons.append("stale_data")
    if age_sec > max_wait_sec:
        reasons.append("wait_timeout")
    if side == "long" and last <= stop:
        reasons.append("hit_stop_while_waiting")
    if side == "short" and last >= stop:
        reasons.append("hit_stop_while_waiting")
    if side == "long" and tp1 and last >= tp1:
        reasons.append("reached_tp_before_entry")
    if side == "short" and tp1 and last <= tp1:
        reasons.append("reached_tp_before_entry")
    if h4 and h1:
        if side == "long" and (h4.get("trend") == "bear" or h1.get("trend") == "bear"):
            reasons.append("trend_flip")
        if side == "short" and (h4.get("trend") == "bull" or h1.get("trend") == "bull"):
            reasons.append("trend_flip")
    if m15 and m15.get("close") and confirm:
        if v5d.confirmation_broken(side, float(m15.get("close") or last), confirm):
            reasons.append("invalid_structure")
    if vol_ratio is not None and vol_ratio < 0.7:
        reasons.append("volume_dried")
    if funding_8h is not None:
        if side == "long" and funding_8h > 0.0008:
            reasons.append("funding_against")
        if side == "short" and funding_8h < -0.0008:
            reasons.append("funding_against")
    dist = v5d.anti_chase_distance(side, last, confirm, atr1h)
    grade = v5d.anti_chase_grade(dist)
    if grade == "forbid":
        reasons.append("hard_chase_limit")
    # Recheck RR at the latest tradable price. Never shrink SL or widen TP.
    rr_near = sc.cost_adjusted_rr(last, stop, tp1) if stop and tp1 else 0.0
    rr_main = sc.cost_adjusted_rr(last, stop, tp2) if stop and tp2 else 0.0
    improved = grade in {"normal", "penalty"} and rr_near >= 1.0 and rr_main >= 2.0
    status = "CANCELLED" if reasons else ("READY" if improved else "WAITING_ENTRY")
    return {
        "status": status,
        "reasons": reasons,
        "rr_near": round(rr_near, 3),
        "rr_main": round(rr_main, 3),
        "anti_chase_grade": grade,
        "original_stop": stop,
        "original_tp1": tp1,
        "original_tp2": tp2,
        "event_id": event_id,
        "shadow": True,
        "webhook": False,
        "slot_impact": False,
        "cooldown_impact": False,
    }


def annotate_shadow(row: dict[str, Any], cfg: dict[str, Any], regime: str) -> dict[str, Any]:
    setup = row.get("setup") or {}
    out = dict(row)
    out["v5e_shadow"] = True
    if v5e_mode(cfg, "regime") != "disabled":
        out["v5e_regime"] = regime
        if setup:
            allowed, why = regime_allows_mode(regime, str(setup.get("mode") or "A"), str(setup.get("side") or "long"))
            out["v5e_regime_gate"] = {"allowed": allowed, "reason": why}
    if not setup:
        return out
    h1 = ((row.get("indicators") or {}).get("h1") or {})
    h4 = ((row.get("indicators") or {}).get("h4") or {})
    m15 = ((row.get("indicators") or {}).get("m15") or {})
    sm = row.get("smart_money") or {}
    side = str(setup.get("side") or "long")
    mode = str(setup.get("mode") or "A")
    rr_near = float(setup.get("rr_near") or 0.0)
    rr_main = float(setup.get("rr_main") or 0.0)
    chase = str(setup.get("anti_chase_grade") or "normal")
    scores = {}
    for group, key in ((2, "scoring_g2"), (3, "scoring_g3"), (4, "scoring_g4")):
        if v5e_mode(cfg, key) == "disabled":
            continue
        scores[f"g{group}"] = score_v5e(group, side, mode, h4, h1, m15, sm, rr_near, rr_main, chase)
    if scores:
        out["v5e_scores"] = scores
    poor_entry = chase in {"wait", "forbid"} or (not row.get("ready") and float(setup.get("composite_score") or 0) >= 65)
    if v5e_mode(cfg, "waiting_entry") != "disabled" and float(setup.get("composite_score") or 0) >= 65 and (poor_entry or not row.get("ready")):
        wait_min = int(((cfg.get("v5e") or {}).get("waiting_entry") or {}).get("max_wait_min") or 30)
        freshness = row.get("freshness") or {}
        out["v5e_waiting"] = waiting_entry_decision(
            setup,
            float(row.get("last") or setup.get("entry") or 0),
            float(h1.get("atr") or 1),
            0,
            max_wait_sec=wait_min * 60,
            h4=h4,
            h1=h1,
            m15=m15,
            funding_8h=(sm or {}).get("funding_8h"),
            fresh=bool(freshness.get("fresh", True)),
            vol_ratio=h1.get("vol_ratio"),
        )
    if v5e_mode(cfg, "exit_b") != "disabled":
        out["v5e_exit_shadow"] = {"plan": "B", "note": "shadow only; formal exit remains TP1 full close"}
    if v5e_mode(cfg, "risk_sim") != "disabled":
        out["v5e_risk_shadow"] = {"max_slots": 3, "note": "simulation only; formal slot rules unchanged"}
    if v5e_mode(cfg, "stage2_tracking") != "disabled" and row.get("ready"):
        out["v5e_stage2_pending"] = {
            "signal_id": f"{row.get('instId')}|{side}|{mode}|{setup.get('confirm_level')}",
            "decision": None,
            "note": "awaiting external Stage-2; no AI code in this repo",
        }
    return out


def record_shadow_scan(results: list[dict[str, Any]], regime: str, now: int) -> int:
    import json
    import os

    path = os.path.join("state", "v5e_shadow.jsonl")
    os.makedirs("state", exist_ok=True)
    written = 0
    with open(path, "a", encoding="utf-8") as fh:
        for row in results:
            if not row.get("v5e_shadow"):
                continue
            rec = {
                "ts": now,
                "instId": row.get("instId"),
                "status": row.get("status"),
                "ready_formal": bool(row.get("ready")),
                "regime": regime,
                "v5e_regime": row.get("v5e_regime"),
                "v5e_regime_gate": row.get("v5e_regime_gate"),
                "v5e_scores": row.get("v5e_scores"),
                "v5e_waiting": row.get("v5e_waiting"),
                "v5e_fixed_retest": row.get("v5e_fixed_retest"),
                "v5e_exit_shadow": row.get("v5e_exit_shadow"),
                "v5e_risk_shadow": row.get("v5e_risk_shadow"),
                "v5e_stage2_pending": row.get("v5e_stage2_pending"),
                "setup_side": (row.get("setup") or {}).get("side"),
                "setup_mode": (row.get("setup") or {}).get("mode"),
                "formal_score": (row.get("setup") or {}).get("composite_score"),
            }
            fh.write(json.dumps(rec, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n")
            written += 1
    return written
