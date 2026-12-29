"""Stage-2 AI is not in this repository. This is the receiving contract only.

The external reviewer must send the response fields below. This module never
reconstructs a past AI decision from later prices.
"""

from __future__ import annotations

import json
import os
from typing import Any

STAGE2_REQUEST_FIELDS = [
    "signal_id",
    "coin",
    "instId",
    "side",
    "mode",
    "score",
    "stage1_score",
    "regime",
    "market_regime",
    "original_entry",
    "entry",
    "stop",
    "sl",
    "tp1",
    "tp2",
    "strategy_version",
]

STAGE2_RESPONSE_FIELDS = [
    "signal_id",
    "coin",
    "side",
    "mode",
    "score",
    "regime",
    "original_entry",
    "ai_finish_time",
    "price_at_reply",
    "sl",
    "tp1",
    "tp2",
    "decision",  # approve | reject | wait | timeout
    "reason",
    "model",
    "model_version",
]

DECISION_ALIASES = {
    "agree": "approve",
    "approve": "approve",
    "reject": "reject",
    "wait": "wait",
    "timeout": "timeout",
    "fail": "timeout",
}

LEDGER_PATH = os.path.join("state", "stage2_decisions.jsonl")

STAGE2_REQUIRED_CHANGES = [
    "Send signal_id, coin, side, mode, score, regime, original_entry, ai_finish_time, price_at_reply, sl, tp1, tp2, decision, reason, model, and model_version.",
    "Use decision approve/reject/wait/timeout. agree is accepted as an alias of approve.",
    "After review, the scanner re-checks latest tradable price, RR, chase distance, and freshness. Do not reuse a stale entry.",
    "Persist every approve, reject, wait, and timeout. Daily and weekly reports compare those buckets independently.",
    "Never back-simulate a missing historical AI decision from later candles.",
]


def normalize_decision(value: Any) -> str | None:
    if value is None:
        return None
    return DECISION_ALIASES.get(str(value).strip().lower())


def validate_stage2_response(payload: dict[str, Any]) -> list[str]:
    missing = [k for k in STAGE2_RESPONSE_FIELDS if k not in payload]
    decision = normalize_decision(payload.get("decision"))
    if payload.get("decision") is not None and decision is None:
        missing.append("decision_invalid")
    return missing


def revalidate_after_ai(
    payload: dict[str, Any],
    latest_price: float,
    rr_near: float,
    chase_grade: str,
    fresh: bool,
    min_rr: float = 1.0,
) -> dict[str, Any]:
    reasons: list[str] = []
    if not fresh:
        reasons.append("stale_after_ai")
    if chase_grade == "forbid":
        reasons.append("chase_after_ai")
    if rr_near < min_rr:
        reasons.append("rr_fail_after_ai")
    original = float(payload.get("original_entry") or payload.get("entry") or 0.0)
    side = str(payload.get("side") or "")
    sl = float(payload.get("sl") or payload.get("stop") or 0.0)
    tp1 = float(payload.get("tp1") or 0.0)
    if side == "long" and latest_price <= sl:
        reasons.append("sl_touched_before_ai_action")
    if side == "short" and latest_price >= sl:
        reasons.append("sl_touched_before_ai_action")
    if side == "long" and tp1 and latest_price >= tp1:
        reasons.append("tp_reached_before_ai_action")
    if side == "short" and tp1 and latest_price <= tp1:
        reasons.append("tp_reached_before_ai_action")
    return {
        "ok": not reasons,
        "reasons": reasons,
        "latest_price": latest_price,
        "original_entry": original,
        "price_drift": None if original <= 0 else (latest_price - original) / original,
        "rr_near": rr_near,
        "chase_grade": chase_grade,
    }


def receive_stage2_decision(payload: dict[str, Any], persist: bool = True) -> dict[str, Any]:
    """Accept one external AI decision. Does not invent missing historical reviews."""
    errors = validate_stage2_response(payload)
    decision = normalize_decision(payload.get("decision"))
    record = {
        "signal_id": payload.get("signal_id"),
        "coin": payload.get("coin") or payload.get("instId"),
        "side": payload.get("side"),
        "mode": payload.get("mode"),
        "score": payload.get("score") or payload.get("stage1_score"),
        "regime": payload.get("regime") or payload.get("market_regime"),
        "original_entry": payload.get("original_entry") or payload.get("entry"),
        "ai_finish_time": payload.get("ai_finish_time") or payload.get("reviewed_at"),
        "price_at_reply": payload.get("price_at_reply") or payload.get("price_at_review"),
        "sl": payload.get("sl") or payload.get("stop"),
        "tp1": payload.get("tp1"),
        "tp2": payload.get("tp2"),
        "decision": decision,
        "reason": payload.get("reason"),
        "model": payload.get("model"),
        "model_version": payload.get("model_version") or payload.get("strategy_version"),
        "valid": not errors,
        "errors": errors,
        "back_simulated": False,
    }
    if persist and record["valid"]:
        os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
        with open(LEDGER_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n")
    return record


def load_stage2_decisions(path: str | None = None) -> list[dict[str, Any]]:
    target = path or LEDGER_PATH
    rows: list[dict[str, Any]] = []
    try:
        with open(target, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rows.append(json.loads(line))
    except OSError:
        return []
    return rows
