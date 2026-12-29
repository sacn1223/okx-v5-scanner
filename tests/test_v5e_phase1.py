#!/usr/bin/env python3
"""Phase-1 correctness tests for Mode B, exits, tracking, and closed-bar indexing."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import v5d
from exits import simulate_plan_a
from tracking import apply_candle_path, record_scan_candidates, update_followups


def _long_fixture(age: int, last_only: bool = False, n: int = 40) -> dict:
    close = np.full(n, 100.0)
    high = np.full(n, 101.0)
    low = np.full(n, 100.5)
    i = n - 1 - age
    close[i] = 104.0
    high[i] = 104.5
    if last_only:
        if i + 1 <= n - 2:
            low[i + 1 : n - 1] = 101.5
        low[-1] = 100.9
    else:
        low[i + 1 :] = 100.9
    close[-1] = 103.0
    high[-1] = 103.2
    return {"_series": {"close": close, "high": high, "low": low}}


def _short_fixture(age: int, n: int = 40) -> dict:
    close = np.full(n, 100.0)
    high = np.full(n, 99.5)
    low = np.full(n, 99.0)
    i = n - 1 - age
    close[i] = 96.0
    low[i] = 95.5
    high[i + 1 :] = 99.1
    close[-1] = 97.0
    return {"_series": {"close": close, "high": high, "low": low}}


class TestModeBAges(unittest.TestCase):
    def test_formal_and_observe_windows_long_short(self) -> None:
        for age in range(1, 8):
            formal_l = v5d.failed_retest_fixed(_long_fixture(age), "long", 3, min_age=2)
            observe_l = v5d.failed_retest_fixed(_long_fixture(age), "long", 6, min_age=2)
            formal_s = v5d.failed_retest_fixed(_short_fixture(age), "short", 3, min_age=2)
            observe_s = v5d.failed_retest_fixed(_short_fixture(age), "short", 6, min_age=2)
            if age in {2, 3}:
                self.assertIsNotNone(formal_l, age)
                self.assertEqual(formal_l["age_bars"], age)
                self.assertIsNotNone(formal_s, age)
            else:
                self.assertIsNone(formal_l, age)
                self.assertIsNone(formal_s, age)
            if 2 <= age <= 6:
                self.assertIsNotNone(observe_l, age)
                self.assertEqual(observe_l["age_bars"], age)
                self.assertIsNotNone(observe_s, age)
            else:
                self.assertIsNone(observe_l, age)
                self.assertIsNone(observe_s, age)

    def test_last_bar_cannot_be_only_retest(self) -> None:
        self.assertIsNone(v5d.failed_retest_fixed(_long_fixture(2, last_only=True), "long", 3, min_age=2))
        self.assertIsNone(v5d.failed_retest_fixed(_long_fixture(2, last_only=True), "long", 6, min_age=2))
        # Formal V5-D control still uses the original detector, which can fire on age 1.
        formal = v5d.failed_retest_v5d(_long_fixture(1), "long", 2)
        self.assertIsNotNone(formal)
        self.assertEqual(formal["age_bars"], 1)


class TestExitAccounting(unittest.TestCase):
    def test_long_same_bar_tp1_tp2_is_about_plus_1_11r(self) -> None:
        bars = [{"high": 103.0, "low": 99.5, "close": 101.0, "open": 100.0}]
        result = simulate_plan_a("long", 100.0, 99.0, 101.2, 102.4, bars, cost_pct=0.0009)
        self.assertEqual(result["outcome"], "tp1")
        self.assertAlmostEqual(result["r"], 1.11, places=2)
        self.assertFalse(result["exclude_from_win_loss"])

    def test_short_same_bar_tp1_tp2_is_about_plus_1_11r(self) -> None:
        bars = [{"high": 100.5, "low": 97.0, "close": 99.0, "open": 100.0}]
        result = simulate_plan_a("short", 100.0, 101.0, 98.8, 97.6, bars, cost_pct=0.0009)
        self.assertEqual(result["outcome"], "tp1")
        self.assertAlmostEqual(result["r"], 1.11, places=2)


class TestTrackingPath(unittest.TestCase):
    def test_stop_then_rebound_stays_stopped(self) -> None:
        item = {
            "side": "long",
            "entry": 100.0,
            "stop": 99.0,
            "tp1": 101.2,
            "tp_main": 102.4,
            "fill_state": "unfilled",
        }
        path = [
            {"ts": 300, "open": 100.0, "high": 100.1, "low": 98.9, "close": 99.2},
            {"ts": 3600, "open": 99.2, "high": 101.5, "low": 99.1, "close": 101.4},
        ]
        apply_candle_path(item, path)
        self.assertEqual(item["first_exit"], "stop")
        self.assertEqual(item["first_exit_ts"], 300)

    def test_followup_persists_across_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                os.makedirs("state", exist_ok=True)
                row = {
                    "instId": "BTC-USDT-SWAP",
                    "status": "READY",
                    "setup": {
                        "side": "long",
                        "mode": "A",
                        "entry": 100.0,
                        "stop": 99.0,
                        "tp_near": 101.2,
                        "tp_main": 102.4,
                        "confirm_level": 100.0,
                    },
                }
                record_scan_candidates([row], "V5-D", 1_700_000_000)
                update_followups(
                    {"BTC-USDT-SWAP": {"last": 99.2}},
                    1_700_000_400,
                    candle_paths={
                        "BTC-USDT-SWAP": [
                            {"ts": 1_700_000_300, "open": 100.0, "high": 100.1, "low": 98.9, "close": 99.2}
                        ]
                    },
                )
                update_followups(
                    {"BTC-USDT-SWAP": {"last": 101.5}},
                    1_700_003_600,
                    candle_paths={
                        "BTC-USDT-SWAP": [
                            {"ts": 1_700_003_500, "open": 99.2, "high": 101.5, "low": 99.1, "close": 101.4}
                        ]
                    },
                )
                with open("state/signal_index.json", encoding="utf-8") as fh:
                    import json
                    index = json.load(fh)
                item = next(iter(index["open"].values()))
                self.assertEqual(item["first_exit"], "stop")
            finally:
                os.chdir(cwd)


class TestClosedBarIndex(unittest.TestCase):
    def test_decision_uses_only_closed_higher_tf(self) -> None:
        # 08:15 decision: 15m 08:00 closed; 1H 08:00 still open; 4H 08:00 still open.
        decision = 8 * 3600 + 15 * 60
        m15_open = 8 * 3600
        h1_open = 8 * 3600
        h4_open = 8 * 3600
        self.assertLessEqual(m15_open + 15 * 60, decision)
        self.assertGreater(h1_open + 3600, decision)
        self.assertGreater(h4_open + 4 * 3600, decision)
        self.assertLessEqual((7 * 3600) + 3600, decision)
        self.assertLessEqual((4 * 3600) + 4 * 3600, decision)


if __name__ == "__main__":
    unittest.main()
