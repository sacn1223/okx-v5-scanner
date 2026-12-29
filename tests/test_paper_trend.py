#!/usr/bin/env python3
"""Paper trend tracker: signals, no-lookahead, and idempotent ledger writes."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import paper_trend as pt


def _book(n: int, start_ms: int, close_fn) -> dict:
    ts = np.array([start_ms + i * pt.DAY_MS for i in range(n)], dtype=float)
    close = np.array([close_fn(i) for i in range(n)], dtype=float)
    return {
        "ts": ts,
        "o": close.copy(),
        "h": close + 1.0,
        "l": close - 1.0,
        "c": close,
        "vol": np.ones(n),
        "quote": np.ones(n),
        "confirm": np.ones(n),
    }


class TestSignals(unittest.TestCase):
    def test_s1a_uses_only_past_lookback(self) -> None:
        close = np.linspace(100, 200, 400)
        self.assertEqual(pt.s1a_signal(close, 365, 365), "long")
        down = np.linspace(200, 100, 400)
        self.assertEqual(pt.s1a_signal(down, 365, 365), "short")
        self.assertIsNone(pt.s1a_signal(close, 10, 365))

    def test_s2b_breakout_excludes_current_bar_from_channel(self) -> None:
        high = np.full(80, 10.0)
        low = np.full(80, 9.0)
        close = np.full(80, 9.5)
        high[-1] = 12.0
        close[-1] = 11.0
        self.assertEqual(pt.s2b_entry(high, low, close, 79, 55), "long")
        close[-1] = 10.0
        self.assertIsNone(pt.s2b_entry(high, low, close, 79, 55))

    def test_closed_view_drops_unconfirmed_and_unfinished(self) -> None:
        start = 1_700_000_000_000
        book = _book(5, start, lambda i: 100 + i)
        book["confirm"][-1] = 0.0
        now = start + 4 * pt.DAY_MS + 1000
        closed = pt.closed_view(book, now)
        self.assertTrue(np.all(closed["confirm"] >= 1.0))
        self.assertTrue(np.all(closed["ts"] + pt.DAY_MS <= now))
        self.assertLess(closed["ts"].size, 5)


class TestIdempotency(unittest.TestCase):
    def test_rerun_same_day_does_not_duplicate(self) -> None:
        start = 1_767_000_000_000
        books = {}
        for i, inst in enumerate(pt.SYMBOLS):
            books[inst] = _book(421, start, lambda k, base=100 + i: base + k * 0.2)
            books[inst]["confirm"][-1] = 0.0
        now = start + 420 * pt.DAY_MS + 1000
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                os.environ["PAPER_START_DATE"] = pt.utc_iso(start + 400 * pt.DAY_MS)[:10]
                # start_ms parses date; set module start via env already read at import.
                pt.START_DATE = os.environ["PAPER_START_DATE"]
                first = pt.run(now_ms=now, books_override=books)
                with open(pt.LEDGER_PATH, encoding="utf-8") as fh:
                    n1 = len([ln for ln in fh if ln.strip()])
                second = pt.run(now_ms=now, books_override=books)
                with open(pt.LEDGER_PATH, encoding="utf-8") as fh:
                    n2 = len([ln for ln in fh if ln.strip()])
                self.assertEqual(n1, n2)
                self.assertEqual(first["start_date"], second["start_date"])
                self.assertIn("S1a", second["strategies"])
                self.assertNotIn("balance", json.dumps(second))
            finally:
                os.chdir(cwd)
                os.environ.pop("PAPER_START_DATE", None)


if __name__ == "__main__":
    unittest.main()
