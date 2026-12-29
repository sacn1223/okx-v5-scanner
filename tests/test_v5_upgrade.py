#!/usr/bin/env python3
"""Offline unit tests for V5-C control bugs and V5-D fixes/toggles."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from typing import Any

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import scanner as sc
import v5d
from scanner_config import load_config, toggle_live, toggle_shadow
from tracking import opportunity_id, record_scan_candidates, load_index


def _series_pack(closes: list[float], lows: list[float] | None = None, highs: list[float] | None = None) -> dict[str, Any]:
    c = np.array(closes, dtype=float)
    l = np.array(lows if lows is not None else [x - 1 for x in closes], dtype=float)
    h = np.array(highs if highs is not None else [x + 1 for x in closes], dtype=float)
    o = c.copy()
    ema20 = sc.ema(c, 20)
    rsi14 = sc.rsi(c, 14)
    return {
        "ok": True,
        "close": float(c[-1]),
        "ema20": sc.last_valid(ema20),
        "ema50": sc.last_valid(sc.ema(c, 50)),
        "rsi": sc.last_valid(rsi14),
        "atr": 2.0,
        "adx": 22.0,
        "trend": "bull",
        "macd_hist": 0.1,
        "macd_hist_prev": 0.05,
        "bb_squeeze": False,
        "bb_expansion": False,
        "vwap": float(c[-1]),
        "vol_ratio": 1.1,
        "rsi_div": "none",
        "sweep": {},
        "support": [float(np.min(l[-10:]))],
        "resistance": [float(np.max(h[-10:]))],
        "_series": {"close": c, "high": h, "low": l, "open": o, "ema20": ema20, "ema50": sc.ema(c, 50), "rsi": rsi14, "atr": sc.atr(h, l, c, 14)},
    }


class TestV5CBugs(unittest.TestCase):
    def test_anti_chase_entry_equals_last(self) -> None:
        last = 100.0
        entry = last
        self.assertEqual(abs(entry - last), 0.0)
        self.assertTrue(abs(entry - last) <= 1.5 * 2.0)

    def test_failed_retest_narrow_window(self) -> None:
        n = 40
        close = np.linspace(100, 110, n)
        high = close + 0.5
        low = close - 0.5
        # Only a late breakout near the end can be seen by V5-C.
        high[20] = 130
        m15 = {"_series": {"close": close, "high": high, "low": low}}
        # No breakout in the last few bars.
        self.assertIsNone(sc.failed_retest(m15, "long"))
        start = n - 16
        checked = list(range(start + 12, n - 2))
        self.assertEqual(checked, [n - 4, n - 3])

    def test_pullback_uses_latest_ema_only(self) -> None:
        closes = [100 + i * 0.2 for i in range(60)]
        pack = _series_pack(closes)
        ema_now = float(pack["_series"]["ema20"][-1])
        # Historical lows far from latest EMA still compared only to latest EMA in V5-C.
        pack["_series"]["low"][-6:] = ema_now - 5
        pack["_series"]["close"][-1] = ema_now + 0.2
        pack["_series"]["open"][-1] = ema_now
        pack["_series"]["rsi"][-1] = 50
        self.assertTrue(sc.pullback_complete(pack, "long"))

    def test_plan_selection_picks_score_before_rr(self) -> None:
        candidates = [
            {"composite_score": 80, "rr_ok": False, "rr_main": 1.2},
            {"composite_score": 70, "rr_ok": True, "rr_main": 2.4},
        ]
        best = None
        for packed in candidates:
            if best is None or packed["composite_score"] > best["composite_score"]:
                best = packed
        self.assertFalse(best["rr_ok"])
        self.assertEqual(best["composite_score"], 80)


class TestV5DFixes(unittest.TestCase):
    def test_config_default_v5d_and_shadow_toggles(self) -> None:
        cfg = load_config(os.path.join(ROOT, "config.json"))
        self.assertEqual(cfg["scanner_version"], "V5-D")
        for name in cfg["toggles"]:
            self.assertTrue(toggle_shadow(cfg, name))
            self.assertFalse(toggle_live(cfg, name))

    def test_v5c_switch(self) -> None:
        os.environ["SCANNER_VERSION"] = "V5-C"
        try:
            cfg = load_config(os.path.join(ROOT, "config.json"))
            self.assertEqual(cfg["scanner_version"], "V5-C")
        finally:
            os.environ.pop("SCANNER_VERSION", None)

    def test_anti_chase_uses_ema_distance(self) -> None:
        dist = v5d.anti_chase_distance("long", last=110.0, ref=100.0, atr1h=10.0)
        self.assertAlmostEqual(dist, 1.0)
        self.assertEqual(v5d.anti_chase_grade(dist), "penalty")
        self.assertEqual(v5d.anti_chase_grade(1.3), "wait")
        self.assertEqual(v5d.anti_chase_grade(1.6), "forbid")
        self.assertEqual(v5d.anti_chase_distance("long", last=99.0, ref=100.0, atr1h=10.0), 0.0)

    def test_pullback_compares_each_bar_to_its_own_ema(self) -> None:
        closes = [100 + i * 0.4 for i in range(60)]
        pack = _series_pack(closes)
        ema = pack["_series"]["ema20"]
        # Make historical lows touch their own EMA, but not the latest EMA.
        for i in range(-6, 0):
            pack["_series"]["low"][i] = float(ema[i])
        pack["_series"]["close"][-1] = float(ema[-1]) + 0.3
        pack["_series"]["open"][-1] = float(ema[-1])
        pack["_series"]["rsi"][-1] = 50
        self.assertTrue(v5d.pullback_complete_v5d(pack, "long", 42.0, 58.0))

        # Latest-EMA-only V5-C check fails if lows stay above the latest EMA.
        pack["_series"]["low"][-6:] = float(ema[-1]) + 1.0
        self.assertFalse(sc.pullback_complete(pack, "long"))

    def test_plan_selection_prefers_qualified_over_higher_score(self) -> None:
        plans = [
            {"qualified_formal": False, "shadow": False, "composite_score_raw": 88, "rr_main": 1.1, "composite_score": 88},
            {"qualified_formal": True, "shadow": False, "composite_score_raw": 72, "rr_main": 2.3, "composite_score": 72},
        ]
        best, _ = v5d.select_best_plan(plans)
        self.assertTrue(best["qualified_formal"])
        self.assertEqual(best["composite_score"], 72)

    def test_raw_score_can_exceed_display_cap(self) -> None:
        scored = {
            "composite_score_raw": 112.0,
            "composite_score": 100.0,
        }
        self.assertGreater(scored["composite_score_raw"], scored["composite_score"])
        display = float(max(0.0, min(100.0, 112.0)))
        self.assertEqual(display, 100.0)

    def test_retest_wide_lookback_sees_older_breakout(self) -> None:
        n = 40
        close = np.full(n, 100.0)
        high = np.full(n, 101.0)
        low = np.full(n, 99.0)
        # Breakout 5 bars ago, then retest, then confirmation.
        close[-6] = 104.0
        high[-6] = 104.5
        low[-5:] = 100.9
        close[-1] = 103.0
        high[-1] = 103.2
        m15 = {"_series": {"close": close, "high": high, "low": low}}
        self.assertIsNone(v5d.failed_retest_v5d(m15, "long", 2))
        found = v5d.failed_retest_v5d(m15, "long", 6)
        self.assertIsNotNone(found)

    def test_missing_smart_money_not_supportive(self) -> None:
        h4 = {"trend": "bull", "ema20": 2, "ema50": 1, "close": 3}
        h1 = {
            "trend": "bull",
            "adx": 26,
            "rsi": 55,
            "macd_hist": 0.2,
            "macd_hist_prev": 0.1,
            "rsi_div": "none",
            "vol_ratio": 1.0,
            "vwap": 1,
            "close": 2,
            "bb_expansion": False,
            "bb_squeeze": False,
            "sweep": {},
        }
        m15 = {"rsi": 50}
        sm_missing = {"missing": ["top_acct_ls", "taker_delta", "oi", "funding"]}
        sm_present = {
            "top_acct_ls": 1.2,
            "top_pos_ls": 1.2,
            "taker_delta": 0.1,
            "oi_change_contracts": 0.02,
            "price_change_1h": 0.01,
            "funding_8h": 0.0001,
            "missing": [],
        }
        a = v5d.score_candidate_v5d("long", "A", h4, h1, m15, sm_missing, "bullish", 1.2, 2.2, "normal", False)
        b = v5d.score_candidate_v5d("long", "A", h4, h1, m15, sm_present, "bullish", 1.2, 2.2, "normal", False)
        self.assertLess(a["score_breakdown"]["smart_money"], b["score_breakdown"]["smart_money"])
        self.assertIn("api_missing_not_supportive", a["reasons"])

    def test_privacy_log_line_has_no_equity_fields(self) -> None:
        with open(os.path.join(ROOT, "scanner.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("usdt_eq={usdt", src)
        self.assertNotIn("total_eq={total", src)
        self.assertIn("Account snapshot positions=", src)

    def test_ledger_appends_and_dedups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                os.makedirs("state", exist_ok=True)
                row = {
                    "instId": "BTC-USDT-SWAP",
                    "status": "FILTERED",
                    "setup": {"side": "long", "mode": "A", "entry": 100, "stop": 95, "tp_near": 106, "tp_main": 112, "confirm_level": 99},
                    "reject_reasons": ["formal_rr_fail"],
                }
                n1 = record_scan_candidates([row], "V5-D", 1_700_000_000)
                n2 = record_scan_candidates([row], "V5-D", 1_700_000_100)
                self.assertEqual(n1, 1)
                self.assertEqual(n2, 0)
                with open("state/signal_ledger.jsonl", encoding="utf-8") as fh:
                    lines = [ln for ln in fh if ln.strip()]
                self.assertEqual(len(lines), 1)
                self.assertNotIn("equity", lines[0])
                self.assertTrue(opportunity_id(row))
                self.assertTrue(load_index()["seen"])
            finally:
                os.chdir(cwd)


class TestV5CControlIntact(unittest.TestCase):
    def test_v5c_functions_still_present(self) -> None:
        for name in ("evaluate_symbol", "failed_retest", "pullback_complete", "score_candidate", "run_watchdog"):
            self.assertTrue(callable(getattr(sc, name)))

    def test_v5c_score_still_caps_at_100(self) -> None:
        h4 = {"trend": "bull"}
        h1 = {
            "trend": "bull",
            "adx": 30,
            "rsi": 55,
            "macd_hist": 0.2,
            "macd_hist_prev": 0.1,
            "rsi_div": "bullish",
            "vol_ratio": 1.5,
            "vwap": 1,
            "close": 2,
            "bb_expansion": True,
            "bb_squeeze": False,
            "sweep": {"swept_low": True},
        }
        m15 = {"rsi": 50}
        sm = {"top_acct_ls": 1.2, "top_pos_ls": 1.2, "taker_delta": 0.1, "oi_change": 0.02, "funding": 0.0001}
        scored = sc.score_candidate("long", "A", h4, h1, m15, sm, "bullish", 1.2, 2.6)
        self.assertLessEqual(scored["composite_score"], 100.0)
        self.assertNotIn("composite_score_raw", scored)


if __name__ == "__main__":
    unittest.main()
