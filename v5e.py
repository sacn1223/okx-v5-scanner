"""V5-E test modules. All features default to shadow/disabled and never auto-promote."""

from __future__ import annotations

from typing import Any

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


def v5e_mode(cfg: dict[str, Any], name: str) -> str:
    item = ((cfg.get("v5e") or {}).get(name) or {})
    if not item or item.get("enabled") is False or str(item.get("apply") or "disabled") == "disabled":
        return "disabled"
    apply = str(item.get("apply") or "shadow").lower()
    return "live" if apply == "live" else "shadow"


def classify_regime(btc_h4: dict[str, Any], btc_h1: dict[str, Any]) -> str:
    if not btc_h4.get("ok") or not btc_h1.get("ok"):
        return "unknown"
    atr = float(btc_h1.get("atr") or 0.0)
    close = float(btc_h1.get("close") or 0.0)
    atr_pct = (atr / close) if close else 0.0
    adx = float(btc_h1.get("adx") or 0.0)
    bull = btc_h4.get("trend") == "bull" and btc_h1.get("trend") == "bull"
    bear = btc_h4.get("trend") == "bear" and btc_h1.get("trend") == "bear"
    if atr_pct >= 0.025 or (btc_h1.get("bb_expansion") and atr_pct >= 0.018):
        return "high_vol_anomaly"
    if bull and adx >= 25:
        return "strong_bull"
    if bear and adx >= 25:
        return "strong_bear"
    if bull:
        return "bull"
    if bear:
        return "bear"
    return "range"


def score_v5e(group: int, side: str, mode: str, h4: dict[str, Any], h1: dict[str, Any], m15: dict[str, Any], sm: dict[str, Any], rr_near: float, rr_main: float, chase_grade: str) -> dict[str, Any]:
    tech = 0.0
    reasons: list[str] = []
    missing: list[str] = list(sm.get("missing") or [])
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
    tech += min(6.0, mom)
    if float(h1.get("vol_ratio") or 1) >= 1.1:
        tech += 4
    if h1.get("sweep"):
        tech += 3
    tech_max = 53.0

    flow = 0.0
    flow_max = 20.0
    if group in {3, 4}:
        if sm.get("top_acct_ls") is None:
            missing.append("top_acct_ls")
        elif (side == "long" and sm["top_acct_ls"] >= 1) or (side == "short" and sm["top_acct_ls"] <= 1):
            flow += 5
        if sm.get("taker_delta") is None:
            missing.append("taker_delta")
        elif (side == "long" and sm["taker_delta"] > 0) or (side == "short" and sm["taker_delta"] < 0):
            flow += 5
        if sm.get("oi_change_contracts") is None:
            missing.append("oi")
        elif sm.get("funding_8h") is None:
            missing.append("funding")
        else:
            flow += 4
        flow += 3  # BTC direction placeholder filled by caller via regime later
    elif group == 2:
        flow_max = 0.0

    risk = 0.0
    risk_max = 27.0
    if chase_grade == "normal":
        risk += 8
    elif chase_grade == "penalty":
        risk += 3
    if rr_near >= 1.0:
        risk += 7
    elif rr_near >= 0.85:
        risk += 3
    if rr_main >= 2.0:
        risk += 7
    risk += 5  # spread/liquidity assumed acceptable after universe filters

    if group == 4:
        # Flow confirms or vetoes; it does not replace technical score.
        raw = tech + risk
        confirm = flow >= 8
        veto = False
        if sm.get("top_acct_ls") is not None and sm.get("taker_delta") is not None:
            if side == "long" and sm["top_acct_ls"] < 0.92 and sm["taker_delta"] < -0.08:
                veto = True
            if side == "short" and sm["top_acct_ls"] > 1.08 and sm["taker_delta"] > 0.08:
                veto = True
        theoretical = tech_max + risk_max
    elif group == 2:
        raw = tech + risk
        confirm = True
        veto = False
        theoretical = tech_max + risk_max
    else:
        raw = tech + flow + risk
        confirm = True
        veto = False
        theoretical = tech_max + flow_max + risk_max

    completeness = 1.0 - (len(set(missing)) / 6.0)
    display = max(0.0, min(100.0, raw))
    can_formal = display >= 65 and confirm and not veto and completeness >= 0.5
    return {
        "group": group,
        "score": round(display, 2),
        "score_raw": round(raw, 2),
        "theoretical_max": theoretical,
        "modules": {"technical": round(tech, 2), "flow": round(flow, 2), "risk": round(risk, 2)},
        "missing": sorted(set(missing)),
        "completeness": round(max(0.0, completeness), 3),
        "can_reach_formal": can_formal,
        "flow_confirm": confirm,
        "flow_veto": veto,
        "reasons": reasons,
        "note": "Score is condition completeness, not win probability. Missing flow is not bullish.",
    }


def waiting_entry_decision(setup: dict[str, Any], last: float, atr1h: float, age_sec: int, max_wait_sec: int = 1800) -> dict[str, Any]:
    side = setup.get("side")
    stop = float(setup.get("stop") or 0)
    tp1 = float(setup.get("tp_near") or 0)
    confirm = float(setup.get("confirm_level") or setup.get("entry") or last)
    reasons = []
    if age_sec > max_wait_sec:
        reasons.append("wait_timeout")
    if side == "long" and last <= stop:
        reasons.append("hit_stop_while_waiting")
    if side == "short" and last >= stop:
        reasons.append("hit_stop_while_waiting")
    if side == "long" and last >= tp1:
        reasons.append("reached_tp_before_entry")
    if side == "short" and last <= tp1:
        reasons.append("reached_tp_before_entry")
    dist = v5d.anti_chase_distance(str(side), last, confirm, atr1h)
    grade = v5d.anti_chase_grade(dist)
    if grade == "forbid":
        reasons.append("hard_chase_limit")
    rr = sc.cost_adjusted_rr(last, stop, tp1) if stop and tp1 else 0.0
    improved = grade in {"normal", "penalty"} and rr >= 1.0
    status = "CANCELLED" if reasons else ("READY" if improved else "WAITING_ENTRY")
    return {"status": status, "reasons": reasons, "rr_near": round(rr, 3), "anti_chase_grade": grade, "shadow": True}


def annotate_shadow(row: dict[str, Any], cfg: dict[str, Any], regime: str) -> dict[str, Any]:
    setup = row.get("setup") or {}
    out = dict(row)
    out["v5e_shadow"] = True
    if v5e_mode(cfg, "regime") != "disabled":
        out["v5e_regime"] = regime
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
    if v5e_mode(cfg, "waiting_entry") != "disabled" and float(setup.get("composite_score") or 0) >= 65 and not row.get("ready"):
        out["v5e_waiting"] = waiting_entry_decision(
            setup,
            float(row.get("last") or setup.get("entry") or 0),
            float(h1.get("atr") or 1),
            0,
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
