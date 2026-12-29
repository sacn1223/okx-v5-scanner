#!/usr/bin/env python3
"""Correctness tests for closed bars, first outcome, LTF resolution, waiting, and Stage-2."""

from __future__ import annotations

import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from closed_bars import candle_closed, last_closed_index
from exits import first_outcome, resolve_with_lower_tf, simulate_plan_a, simulate_partial_plan
from scanner_config import load_config
from stage2_interface import receive_stage2_decision, validate_stage2_response
from tracking import apply_candle_path
import v5e


def _candles(opens: list[int], confirm: list[float] | None = None) -> dict:
    n = len(opens)
    return {
        "ts": np.array(opens, dtype=float),
        "o": np.ones(n),
        "h": np.ones(n),
        "l": np.ones(n),
        "c": np.ones(n),
        "vol": np.ones(n),
        "quote": np.ones(n),
        "confirm": np.array(confirm if confirm is not None else [1.0] * n, dtype=float),
    }


class TestNoLookahead(unittest.TestCase):
    def test_0815_tpe_closed_set(self) -> None:
        # 08:15 TPE = 00:15 UTC.
        decision = 15 * 60 * 1000
        m15 = _candles([0, 15 * 60 * 1000])
        h1 = _candles([0])  # 08:00-09:00 TPE still open at 08:15
        h1_prev = _candles([-3600 * 1000, 0])
        h4 = _candles([-4 * 3600 * 1000, 0])
        self.assertEqual(last_closed_index(m15, "15m", decision), 0)
        self.assertEqual(last_closed_index(h1, "1H", decision), -1)
        self.assertEqual(last_closed_index(h1_prev, "1H", decision), 0)
        self.assertEqual(last_closed_index(h4, "4H", decision), 0)
        self.assertTrue(candle_closed(0, "15m", decision, 1.0))
        self.assertFalse(candle_closed(0, "1H", decision, 1.0))
        self.assertFalse(candle_closed(0, "15m", decision, 0.0))

    def test_unconfirmed_bar_is_rejected(self) -> None:
        decision = 15 * 60 * 1000
        m15 = _candles([0], confirm=[0.0])
        self.assertEqual(last_closed_index(m15, "15m", decision), -1)


class TestFirstOutcome(unittest.TestCase):
    def test_tp1_only(self) -> None:
        bars = [{"ts": 1, "high": 101.3, "low": 99.6, "close": 101.2, "open": 100.0}]
        result = first_outcome("long", 100.0, 99.0, 101.2, 102.4, bars, cost_pct=0.0009)
        self.assertEqual(result["outcome"], "tp1")
        self.assertAlmostEqual(result["r"], 1.11, places=2)

    def test_tp1_tp2_without_sl_uses_tp1_rule(self) -> None:
        bars = [{"ts": 1, "high": 103.0, "low": 99.5, "close": 101.0, "open": 100.0}]
        result = simulate_plan_a("long", 100.0, 99.0, 101.2, 102.4, bars, cost_pct=0.0009)
        self.assertEqual(result["outcome"], "tp1")
        self.assertAlmostEqual(result["r"], 1.11, places=2)
        short = simulate_plan_a("short", 100.0, 101.0, 98.8, 97.6, [{"ts": 1, "high": 100.5, "low": 97.0, "close": 99.0, "open": 100.0}], cost_pct=0.0009)
        self.assertEqual(short["outcome"], "tp1")
        self.assertAlmostEqual(short["r"], 1.11, places=2)

    def test_sl_only_is_loss(self) -> None:
        bars = [{"ts": 1, "high": 100.2, "low": 98.9, "close": 99.0, "open": 100.0}]
        result = first_outcome("long", 100.0, 99.0, 101.2, 102.4, bars, cost_pct=0.0009)
        self.assertEqual(result["outcome"], "stop")
        self.assertLess(result["r"], 0)

    def test_same_bar_without_ltf_is_ambiguous(self) -> None:
        bars = [{"ts": 0, "high": 101.5, "low": 98.9, "close": 100.0, "open": 100.0}]
        result = first_outcome("long", 100.0, 99.0, 101.2, 102.4, bars, cost_pct=0.0009)
        self.assertEqual(result["outcome"], "ambiguous")
        self.assertTrue(result["exclude_from_win_loss"])
        self.assertIsNotNone(result["r_conservative"])
        self.assertIsNotNone(result["r_optimistic"])

    def test_ltf_resolves_stop_first(self) -> None:
        parent = {"ts": 0, "high": 101.5, "low": 98.9, "close": 100.0, "open": 100.0}
        lower = [
            {"ts": 0, "high": 100.1, "low": 98.9, "close": 99.2, "open": 100.0},
            {"ts": 5 * 60 * 1000, "high": 101.5, "low": 99.1, "close": 101.4, "open": 99.2},
        ]
        resolved = resolve_with_lower_tf("long", parent, 99.0, 101.2, 102.4, lower)
        self.assertEqual(resolved["outcome"], "stop")
        result = first_outcome("long", 100.0, 99.0, 101.2, 102.4, [parent], lower_tf=lower, cost_pct=0.0009)
        self.assertEqual(result["outcome"], "stop")
        self.assertFalse(result["exclude_from_win_loss"])


class TestTrackingPermanentStop(unittest.TestCase):
    def test_minute5_stop_minute60_tp_stays_stop(self) -> None:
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
        self.assertEqual(item["fill_state"], "simulated")
        self.assertIsNotNone(item["mfe_r"])
        self.assertIsNotNone(item["mae_r"])


class TestWaitingAndScore(unittest.TestCase):
    def test_waiting_keeps_original_sl_tp(self) -> None:
        setup = {"side": "long", "stop": 99.0, "tp_near": 101.2, "tp_main": 102.4, "confirm_level": 100.0, "entry": 100.8, "event_id": "e1"}
        decision = v5e.waiting_entry_decision(setup, 100.1, 1.0, 300, max_wait_sec=1800, h4={"trend": "bull"}, h1={"trend": "bull"})
        self.assertEqual(decision["original_stop"], 99.0)
        self.assertEqual(decision["original_tp1"], 101.2)
        self.assertEqual(decision["event_id"], "e1")
        self.assertFalse(decision["webhook"])

    def test_missing_whale_does_not_help_group3(self) -> None:
        scored = v5e.score_v5e(3, "long", "A", {"trend": "bull"}, {"trend": "bull", "adx": 26, "rsi": 55, "macd_hist": 0.2, "macd_hist_prev": 0.1, "vol_ratio": 1.2, "close": 2, "ema20": 1}, {"rsi": 50}, {"missing": ["offline"]}, 1.2, 2.2, "normal")
        self.assertIn("top_acct_ls", scored["missing"])
        self.assertEqual(scored["modules"]["flow"], 0.0)
        self.assertIn("whale_history_missing_not_bullish", scored["reject_reasons"])

    def test_v5e_defaults_not_live(self) -> None:
        cfg = load_config(os.path.join(ROOT, "config.json"))
        self.assertEqual(cfg["scanner_version"], "V5-D")
        for name, item in cfg["v5e"].items():
            self.assertNotEqual(item.get("apply"), "live", name)


class TestStage2Contract(unittest.TestCase):
    def test_required_fields_and_no_back_simulation(self) -> None:
        payload = {
            "signal_id": "s1",
            "coin": "BTC-USDT-SWAP",
            "side": "long",
            "mode": "A",
            "score": 70,
            "regime": "bull",
            "original_entry": 100.0,
            "ai_finish_time": "2026-12-29T00:00:00Z",
            "price_at_reply": 100.1,
            "sl": 99.0,
            "tp1": 101.2,
            "tp2": 102.4,
            "decision": "approve",
            "reason": "trend intact",
            "model": "external",
            "model_version": "x",
        }
        self.assertEqual(validate_stage2_response(payload), [])
        rec = receive_stage2_decision(payload, persist=False)
        self.assertTrue(rec["valid"])
        self.assertFalse(rec["back_simulated"])
        self.assertEqual(rec["decision"], "approve")


class TestPartialPlan(unittest.TestCase):
    def test_unsplitable_size_falls_back(self) -> None:
        bars = [{"ts": 1, "high": 101.3, "low": 99.6, "close": 101.2, "open": 100.0}]
        result = simulate_partial_plan("B", "long", 100.0, 99.0, 101.2, 102.4, bars, split_ok=False)
        self.assertFalse(result["split_executable"])
        self.assertEqual(result["fallback_plan"], "A")


if __name__ == "__main__":
    unittest.main()
