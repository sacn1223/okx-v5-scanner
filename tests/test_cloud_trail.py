"""Mocked tests for cloud_trail.py (no network, no keys)."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloud_trail as ct


NOW = int(time.time() * 1000)


class FakeAPI:
    has_keys = True

    def __init__(self, positions, algos, orders, candles, tick="0.0001", amend_ok=True):
        self.positions = positions
        self.algos = algos
        self.orders = orders
        self.candles = candles  # list of [ts, o, h, l, c]
        self.tick = tick
        self.amend_ok = amend_ok
        self.posts = []
        self.fresh_override = None

    def data(self, path):
        if path.startswith("/api/v5/account/positions"):
            return self.positions
        if "orders-algo-pending" in path:
            ot = "oco" if "ordType=oco" in path else "conditional"
            src = self.fresh_override if (self.fresh_override is not None and "instId=" in path) else self.algos
            return [a for a in src if a["ordType"] == ot]
        if "orders-history" in path:
            return self.orders
        raise AssertionError(path)

    def pub(self, path):
        if "instruments" in path:
            return [{"tickSz": self.tick}]
        if "history-candles" in path:
            after = int(path.split("after=")[1])
            rows = [c for c in self.candles if int(c[0]) < after]
            return rows[-100:]
        if "market/candles" in path:
            return list(reversed(self.candles))[:300]
        raise AssertionError(path)

    def req(self, method, path, body=None, tries=3):
        assert method == "POST" and path == "/api/v5/trade/amend-algos", (method, path)
        self.posts.append(body)
        return {"code": "0" if self.amend_ok else "1", "data": [{"sCode": "0" if self.amend_ok else "51000"}]}


def pos(inst="AAA-USDT-SWAP", side="long", entry=100.0, mark=100.0, ctime=None, mgn="isolated"):
    return {"instId": inst, "pos": "1" if side == "long" else "-1", "posSide": "net", "avgPx": str(entry),
            "markPx": str(mark), "last": str(mark), "mgnMode": mgn, "posId": "p1", "cTime": str(ctime or NOW - 3600_000)}


def algo(inst="AAA-USDT-SWAP", sl=95.0, tp=110.0, side="sell", aid="a1"):
    return {"instId": inst, "algoId": aid, "algoClOrdId": "", "ordType": "oco", "side": side,
            "slTriggerPx": "" if sl is None else str(sl), "tpTriggerPx": "" if tp is None else str(tp), "cTime": "1"}


def order(inst="AAA-USDT-SWAP", cl="v5dAAA1", side="buy", sl=95.0, ctime=None, reduce="false"):
    return {"instId": inst, "clOrdId": cl, "ordId": "o" + cl, "side": side, "state": "filled", "reduceOnly": reduce,
            "cTime": str(ctime or NOW - 3600_000), "uTime": str(ctime or NOW - 3600_000),
            "attachAlgoOrds": [{"slTriggerPx": str(sl), "tpTriggerPx": "110"}]}


def candles_with_high(high, low=99.0, n=60, start=None):
    start = start or NOW - 3600_000
    rows = [[start + i * 60000, 100, 100.5, low, 100] for i in range(n)]
    rows[n // 2][2] = high
    return rows


class RuleTests(unittest.TestCase):
    def test_rule_matches_local(self):
        sys.path.insert(0, "/workspace/okx-v5")
        try:
            import profit_trail as pt
        except Exception:
            self.skipTest("local profit_trail not available")
        for peak in [0.2, 0.99, 1.0, 1.2, 1.5, 1.8, 2.0, 2.3, 2.5, 3.1, 4.0]:
            for side in ("long", "short"):
                entry, osl = (100.0, 95.0) if side == "long" else (100.0, 105.0)
                price = entry + (1 if side == "long" else -1) * peak * 5 * 0.9
                a = ct.compute_target(side, entry, osl, peak, price, osl, 0.01)
                b = pt.compute_target(side, entry, osl, peak, price, osl, 0.01)
                self.assertEqual(a["target"], b["target"], (peak, side))

    def test_steps(self):
        self.assertIsNone(ct.lock_r_for_peak(0.99))
        self.assertEqual(ct.lock_r_for_peak(1.0), "be")
        self.assertEqual(ct.lock_r_for_peak(1.5), 0.5)
        self.assertEqual(ct.lock_r_for_peak(2.0), 1.0)
        self.assertEqual(ct.lock_r_for_peak(2.3), 1.25)
        self.assertEqual(ct.lock_r_for_peak(2.49), 1.25)


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "s.json")

    def run_ct(self, api, dry=True):
        return ct.run(dry_run=dry, api=api, state_path=self.state)

    def test_below_1r_no_move(self):
        api = FakeAPI([pos(mark=102)], [algo()], [order()], candles_with_high(104.0))
        rep = self.run_ct(api, dry=False)
        self.assertEqual(rep["moves"], [])
        self.assertEqual(api.posts, [])
        self.assertAlmostEqual(rep["bot_positions"][0]["peak_r"], 0.8)

    def test_peak_1r_moves_to_breakeven_live(self):
        api = FakeAPI([pos(mark=104)], [algo()], [order()], candles_with_high(105.2))
        rep = self.run_ct(api, dry=False)
        self.assertEqual(len(api.posts), 1)
        self.assertEqual(api.posts[0]["newSlTriggerPx"], "100.1200")
        self.assertNotIn("newTpTriggerPx", api.posts[0])
        self.assertEqual(rep["moves"][0]["action"], "amended_sl")

    def test_dry_run_never_posts(self):
        api = FakeAPI([pos(mark=104)], [algo()], [order()], candles_with_high(105.2))
        rep = self.run_ct(api, dry=True)
        self.assertEqual(api.posts, [])
        self.assertEqual(rep["moves"][0]["action"], "would_move_sl")
        self.assertFalse(os.path.exists(self.state))

    def test_manual_position_skipped(self):
        api = FakeAPI([pos(mark=106)], [algo()], [order(cl="")], candles_with_high(108))
        rep = self.run_ct(api, dry=False)
        self.assertEqual(rep["skipped_manual"], ["AAA-USDT-SWAP"])
        self.assertEqual(api.posts, [])

    def test_codex_gemini_prefix(self):
        for cl in ("cdxABC", "gmnXYZ"):
            api = FakeAPI([pos(mark=104)], [algo()], [order(cl=cl)], candles_with_high(105.2))
            rep = self.run_ct(api, dry=True)
            self.assertEqual(len(rep["bot_positions"]), 1, cl)

    def test_never_loosen_when_local_already_tighter(self):
        # local daemon already moved SL to lock +1R (105); peak 2.1R -> target 105; no move
        api = FakeAPI([pos(mark=109)], [algo(sl=105.0)], [order()], candles_with_high(110.5))
        rep = self.run_ct(api, dry=False)
        self.assertEqual(api.posts, [])
        self.assertEqual(rep["bot_positions"][0]["original_sl"], 95.0)

    def test_race_live_sl_moved_before_amend(self):
        api = FakeAPI([pos(mark=104)], [algo()], [order()], candles_with_high(105.2))
        api.fresh_override = [algo(sl=101.0)]
        rep = self.run_ct(api, dry=False)
        self.assertEqual(api.posts, [])
        self.assertEqual(rep["moves"][0]["action"], "skip_live_sl_tighter")

    def test_original_from_attached_after_be_move_without_state(self):
        # SL already at BE 100.12, no cached state: original must come from attached SL 95
        api = FakeAPI([pos(mark=106)], [algo(sl=100.12)], [order(sl=95.0)], candles_with_high(108.0))
        rep = self.run_ct(api, dry=True)
        bp = rep["bot_positions"][0]
        self.assertEqual(bp["original_sl_source"], "opening_order_attached_sl")
        self.assertAlmostEqual(bp["R"], 5.0)
        # peak 1.6R -> lock 0.5R = 102.5
        self.assertEqual(rep["moves"][0]["new_sl"], "102.5000")

    def test_unknown_original_skipped(self):
        o = order()
        o["attachAlgoOrds"] = []
        api = FakeAPI([pos(mark=106)], [algo(sl=100.12)], [o], candles_with_high(108.0))
        rep = self.run_ct(api, dry=False)
        self.assertIn("unknown", rep["bot_positions"][0]["note"])
        self.assertEqual(api.posts, [])

    def test_cross_margin_skipped(self):
        api = FakeAPI([pos(mark=106, mgn="cross")], [algo()], [order()], candles_with_high(108))
        rep = self.run_ct(api, dry=False)
        self.assertEqual(api.posts, [])

    def test_multiple_sl_algos_not_amended(self):
        api = FakeAPI([pos(mark=104)], [algo(), algo(aid="a2", sl=94, tp=None)], [order()], candles_with_high(105.2))
        rep = self.run_ct(api, dry=False)
        self.assertEqual(api.posts, [])
        self.assertEqual(rep["moves"][0]["action"], "skip_not_exactly_one_sl_algo")

    def test_short_trail(self):
        api = FakeAPI([pos(side="short", mark=94)], [algo(sl=105.0, tp=90, side="buy")],
                      [order(side="sell", sl=105.0)], candles_with_high(100.5, low=92.0))
        rep = self.run_ct(api, dry=False)
        # peak low 92 -> 1.6R -> lock 0.5R -> 97.5
        self.assertEqual(api.posts[0]["newSlTriggerPx"], "97.5000")

    def test_min_distance_cap(self):
        # peak high but price fell back near entry: target capped 0.15% below price
        api = FakeAPI([pos(mark=100.5)], [algo()], [order()], candles_with_high(111))
        rep = self.run_ct(api, dry=True)
        self.assertLessEqual(float(rep["moves"][0]["new_sl"]), 100.5 * (1 - 0.0015) + 1e-9)

    def test_pagination_old_position(self):
        start = NOW - 600 * 60000
        rows = candles_with_high(100.5, n=600, start=start)
        rows[10][2] = 106.0  # old peak beyond the latest 300 bars
        api = FakeAPI([pos(mark=101, ctime=start)], [algo()], [order(ctime=start)], rows)
        rep = self.run_ct(api, dry=True)
        self.assertAlmostEqual(rep["bot_positions"][0]["peak_px"], 106.0)
        self.assertEqual(rep["moves"][0]["new_sl"], "100.1200")

    def test_state_saved_and_pruned(self):
        api = FakeAPI([pos(mark=102)], [algo()], [order()], candles_with_high(104.0))
        self.run_ct(api, dry=False)
        st = ct.load_json(self.state)
        self.assertEqual(len(st["positions"]), 1)
        api2 = FakeAPI([], [], [], [])
        self.run_ct(api2, dry=False)
        self.assertEqual(ct.load_json(self.state)["positions"], {})

    def test_post_whitelist(self):
        api = ct.OKX()
        with self.assertRaises(RuntimeError):
            api.req("POST", "/api/v5/trade/order")
        with self.assertRaises(RuntimeError):
            api.req("POST", "/api/v5/trade/cancel-algos")
        with self.assertRaises(RuntimeError):
            api.req("GET", "/api/v5/asset/balances")


if __name__ == "__main__":
    unittest.main()
