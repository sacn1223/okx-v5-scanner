"""Load scanner version and independently toggleable V5-D parameters."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from typing import Any

CONFIG_PATH = os.environ.get("SCANNER_CONFIG", "config.json")

DEFAULT_TOGGLES: dict[str, dict[str, Any]] = {
    "mode_c": {"enabled": True, "apply": "shadow"},
    "rsi_relaxed": {"enabled": True, "apply": "shadow"},
    "adx_weak_observe": {"enabled": True, "apply": "shadow"},
    "bb_squeeze_watch": {"enabled": True, "apply": "shadow"},
    "rr_observe_tier": {"enabled": True, "apply": "shadow"},
    "cooldown_60m": {"enabled": True, "apply": "shadow"},
    "retest_bars_2_6": {"enabled": True, "apply": "shadow"},
}

DEFAULT_V5E: dict[str, dict[str, Any]] = {
    "waiting_entry": {"enabled": True, "apply": "shadow", "max_wait_min": 30},
    "scoring_g2": {"enabled": True, "apply": "shadow"},
    "scoring_g3": {"enabled": True, "apply": "shadow"},
    "scoring_g4": {"enabled": True, "apply": "shadow"},
    "regime": {"enabled": True, "apply": "shadow"},
    "exit_b": {"enabled": True, "apply": "shadow"},
    "exit_c": {"enabled": False, "apply": "disabled"},
    "exit_d": {"enabled": False, "apply": "disabled"},
    "risk_sim": {"enabled": True, "apply": "shadow"},
    "stage2_tracking": {"enabled": True, "apply": "shadow"},
}

DEFAULT_CONFIG: dict[str, Any] = {
    "scanner_version": "V5-D",
    "toggles": deepcopy(DEFAULT_TOGGLES),
    "v5e": deepcopy(DEFAULT_V5E),
}


def _normalize_apply(value: Any) -> str:
    text = str(value or "shadow").strip().lower()
    if text in {"live", "formal", "on"}:
        return "live"
    return "shadow"


def load_config(path: str | None = None) -> dict[str, Any]:
    cfg = deepcopy(DEFAULT_CONFIG)
    config_path = path or CONFIG_PATH
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            version = str(raw.get("scanner_version") or cfg["scanner_version"]).strip().upper()
            if version in {"V5-C", "V5C", "C"}:
                cfg["scanner_version"] = "V5-C"
            else:
                cfg["scanner_version"] = "V5-D"
            v5e_in = raw.get("v5e") or {}
            if isinstance(v5e_in, dict):
                for name, default in DEFAULT_V5E.items():
                    item = v5e_in.get(name, default)
                    if isinstance(item, dict):
                        apply = str(item.get("apply") or default["apply"]).strip().lower()
                        if apply not in {"disabled", "shadow", "live"}:
                            apply = "shadow"
                        # Never auto-promote: live must be explicit.
                        cfg["v5e"][name] = {
                            "enabled": bool(item.get("enabled", default["enabled"])),
                            "apply": apply,
                        }
                        if "max_wait_min" in default:
                            cfg["v5e"][name]["max_wait_min"] = int(item.get("max_wait_min") or default["max_wait_min"])
            incoming = raw.get("toggles") or {}
            if isinstance(incoming, dict):
                for name, default in DEFAULT_TOGGLES.items():
                    item = incoming.get(name, default)
                    if isinstance(item, bool):
                        cfg["toggles"][name] = {"enabled": item, "apply": "shadow"}
                    elif isinstance(item, dict):
                        cfg["toggles"][name] = {
                            "enabled": bool(item.get("enabled", default["enabled"])),
                            "apply": _normalize_apply(item.get("apply", default["apply"])),
                        }
    except (OSError, json.JSONDecodeError):
        pass

    env_version = (os.environ.get("SCANNER_VERSION") or "").strip().upper()
    if env_version in {"V5-C", "V5C", "C"}:
        cfg["scanner_version"] = "V5-C"
    elif env_version in {"V5-D", "V5D", "D"}:
        cfg["scanner_version"] = "V5-D"
    return cfg


def toggle_enabled(cfg: dict[str, Any], name: str) -> bool:
    item = (cfg.get("toggles") or {}).get(name) or {}
    return bool(item.get("enabled"))


def toggle_live(cfg: dict[str, Any], name: str) -> bool:
    item = (cfg.get("toggles") or {}).get(name) or {}
    return bool(item.get("enabled")) and str(item.get("apply") or "shadow") == "live"


def toggle_shadow(cfg: dict[str, Any], name: str) -> bool:
    item = (cfg.get("toggles") or {}).get(name) or {}
    return bool(item.get("enabled")) and str(item.get("apply") or "shadow") != "live"
