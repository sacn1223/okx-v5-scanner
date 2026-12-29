"""Stage-2 AI is not in this repository. This is the receiving contract only."""

from __future__ import annotations

from typing import Any

STAGE2_REQUEST_FIELDS = [
    "signal_id",
    "instId",
    "side",
    "mode",
    "stage1_score",
    "market_regime",
    "entry",
    "stop",
    "tp1",
    "tp2",
    "strategy_version",
]

STAGE2_RESPONSE_FIELDS = [
    "signal_id",
    "decision",  # agree | reject | wait | timeout | fail
    "reason",
    "model",
    "reviewed_at",
    "price_at_review",
    "strategy_version",
]


def validate_stage2_response(payload: dict[str, Any]) -> list[str]:
    missing = [k for k in STAGE2_RESPONSE_FIELDS if k not in payload]
    if payload.get("decision") not in {None, "agree", "reject", "wait", "timeout", "fail"}:
        missing.append("decision_invalid")
    return missing


STAGE2_REQUIRED_CHANGES = [
    "Accept signal_id and echo it in the AI decision payload.",
    "Return agree/reject/wait/timeout/fail plus reason, model, reviewed_at, and price_at_review.",
    "After review, re-check latest price, RR, chase distance, and freshness before any user-facing action.",
    "Do not reuse a stale entry price from the original webhook.",
    "Persist decisions so Stage-1 vs AI outcomes can be compared without reconstructing past AI choices from future prices.",
]
