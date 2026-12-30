#!/usr/bin/env python3
"""Cloud backup of the OKX profit-protection trailing stop (GitHub Actions).

Mirrors /workspace/okx-v5/profit_trail.py (local daemon, runs every 60 s) so the
trailing stop keeps moving while the local box is asleep. OKX mainnet, USDT SWAP.

Rule (user, 2026-12-30). R = |entry - original SL|; peak = best favourable excursion
since the position opened (1m candle extremes + mark/last):
  peak >= +1.0R : SL -> breakeven + fees (entry +/- 0.12%)
  peak >= +1.5R : SL -> lock +0.5R
  peak >= +2.0R : SL -> lock +1.0R
  beyond        : lock = peak - 1R, advanced in >= 0.25R steps
  never loosen; SL stays >= 0.15% from current price; tick rounded; TP untouched.

Safety:
  * only positions whose opening order clOrdId starts with v5 / cdx / gmn
  * isolated margin only
  * ONLY amends an existing SL algo in place (POST /api/v5/trade/amend-algos).
    Never places, cancels, opens or closes anything.
  * re-reads the live exchange SL right before amending and only tightens
  * original SL: opening order's attached SL (immutable record) -> cached state ->
    current exchange SL only if still on the loss side of entry; otherwise skip.

Credentials come only from env OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE and are
never printed.

CLI:
  cloud_trail.py --dry-run     read live state, print plan, change nothing
  cloud_trail.py               run once for real
  exit code 0 unless --strict and an error happened
"""
import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (okx-v5-cloud-trail)"
TPE = dt.timezone(dt.timedelta(hours=8))
STATE_PATH = os.environ.get("CLOUD_TRAIL_STATE", os.path.join("cloud_trail_state", "cloud_trail_state.json"))

FEE_BUF = 0.0012
MIN_DIST_PCT = 0.0015
STEP_R = 0.25
BOT_PREFIXES = ("v5", "cdx", "gmn")


def tpe_str(ms=None):
    t = dt.datetime.fromtimestamp(ms / 1000.0, TPE) if ms else dt.datetime.now(TPE)
    return t.strftime("%Y-%m-%d %H:%M:%S TPE")


def fnum(v, default=None):
    try:
        if v in (None, ""):
            return default
        return float(v)
    except Exception:
        return default


def load_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json_atomic(path, obj):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ---------------------------------------------------------------- pure rule logic (same as profit_trail.py)
def lock_r_for_peak(peak_r):
    if peak_r is None or peak_r < 1.0 - 1e-9:
        return None
    if peak_r < 1.5 - 1e-9:
        return "be"
    if peak_r < 2.0 - 1e-9:
        return 0.5
    raw = peak_r - 1.0
    steps = math.floor(raw / STEP_R + 1e-9)
    return round(max(1.0, steps * STEP_R), 4)


def _dec(tick):
    return max(0, -int(math.floor(math.log10(tick))))


def floor_tick(px, tick):
    if not tick or tick <= 0:
        return px
    return round(math.floor(px / tick + 1e-9) * tick, _dec(tick))


def ceil_tick(px, tick):
    if not tick or tick <= 0:
        return px
    return round(math.ceil(px / tick - 1e-9) * tick, _dec(tick))


def compute_target(side, entry, orig_sl, peak_r, price, current_sl, tick=0.0):
    d = 1 if side == "long" else -1
    r_dist = abs(entry - orig_sl)
    out = {"target": None, "lock_r": None, "reason": ""}
    if r_dist <= 0 or not price:
        out["reason"] = "invalid R distance or price"
        return out
    lock = lock_r_for_peak(peak_r)
    if lock is None:
        out["reason"] = "peak %.2fR < +1R: keep original SL" % (peak_r if peak_r is not None else 0.0)
        return out
    if lock == "be":
        tgt, reason = entry * (1.0 + d * FEE_BUF), "+%.2fR peak >= +1R: SL to breakeven + fees" % peak_r
    else:
        tgt, reason = entry + d * lock * r_dist, "+%.2fR peak: lock +%.2fR" % (peak_r, lock)
    tgt = floor_tick(tgt, tick) if side == "long" else ceil_tick(tgt, tick)
    if side == "long":
        cap = floor_tick(price * (1.0 - MIN_DIST_PCT), tick)
        if tgt > cap:
            tgt = cap
            reason += "; capped %.2f%% below price" % (MIN_DIST_PCT * 100)
    else:
        cap = ceil_tick(price * (1.0 + MIN_DIST_PCT), tick)
        if tgt < cap:
            tgt = cap
            reason += "; capped %.2f%% above price" % (MIN_DIST_PCT * 100)
    out.update(lock_r=lock, reason=reason)
    if current_sl is not None:
        min_step = tick if tick else 0.0
        if side == "long" and tgt < current_sl + max(min_step, 1e-12):
            out["reason"] = reason + "; current SL %s already >= target %s (never loosen)" % (current_sl, tgt)
            return out
        if side == "short" and tgt > current_sl - max(min_step, 1e-12):
            out["reason"] = reason + "; current SL %s already <= target %s (never loosen)" % (current_sl, tgt)
            return out
    if (side == "long" and tgt >= price) or (side == "short" and tgt <= price):
        out["reason"] = reason + "; target on wrong side of price"
        return out
    out["target"] = tgt
    return out


def fmt_px(px, tick):
    if not tick or tick <= 0:
        return "%g" % px
    return ("%." + str(_dec(tick)) + "f") % px


# ---------------------------------------------------------------- OKX client
class OKX:
    """Reads + in-place algo SL amend only."""
    ALLOWED_POST = ("/api/v5/trade/amend-algos",)

    def __init__(self):
        self._k = (os.environ.get("OKX_API_KEY") or "").strip()
        self._s = (os.environ.get("OKX_SECRET_KEY") or "").strip()
        self._p = (os.environ.get("OKX_PASSPHRASE") or "").strip()

    @property
    def has_keys(self):
        return bool(self._k and self._s and self._p)

    def req(self, method, path, body=None, tries=3):
        if path.startswith("/api/v5/asset/"):
            raise RuntimeError("blocked asset endpoint")
        if method != "GET" and path not in self.ALLOWED_POST:
            raise RuntimeError("blocked endpoint " + path)
        b = json.dumps(body, separators=(",", ":")) if body is not None else ""
        last = None
        for attempt in range(tries):
            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            sign = base64.b64encode(hmac.new(self._s.encode(), (ts + method + path + b).encode(), hashlib.sha256).digest()).decode()
            r = urllib.request.Request("https://www.okx.com" + path, data=(b.encode() if b else None), method=method, headers={
                "OK-ACCESS-KEY": self._k, "OK-ACCESS-SIGN": sign, "OK-ACCESS-TIMESTAMP": ts,
                "OK-ACCESS-PASSPHRASE": self._p, "Content-Type": "application/json", "User-Agent": UA})
            try:
                with urllib.request.urlopen(r, timeout=20) as resp:
                    j = json.loads(resp.read().decode())
                    if j.get("code") == "0" or method != "GET":
                        return j
                    last = j
            except urllib.error.HTTPError as e:
                try:
                    last = json.loads(e.read().decode())
                except Exception:
                    last = {"http": e.code}
                if method != "GET" and e.code < 500:
                    return last
            except Exception as e:
                last = {"error": type(e).__name__}
            time.sleep(0.5 * (attempt + 1))
        return last or {"code": "-1"}

    def data(self, path):
        j = self.req("GET", path)
        if not isinstance(j, dict) or j.get("code") != "0":
            raise RuntimeError("OKX GET failed %s: %s" % (path.split("?")[0], (j or {}).get("code") if isinstance(j, dict) else "?"))
        return j.get("data") or []

    def pub(self, path):
        r = urllib.request.Request("https://www.okx.com" + path, headers={"User-Agent": UA})
        with urllib.request.urlopen(r, timeout=20) as resp:
            j = json.loads(resp.read().decode())
        return j.get("data") or []


# ---------------------------------------------------------------- data helpers
def fetch_positions(api):
    out = []
    for p in api.data("/api/v5/account/positions?instType=SWAP"):
        sz = fnum(p.get("pos"), 0.0) or 0.0
        if sz == 0:
            continue
        ps = p.get("posSide")
        side = ps if ps in ("long", "short") else ("long" if sz > 0 else "short")
        out.append(dict(instId=p["instId"], side=side, sz=abs(sz), entry=fnum(p.get("avgPx")),
                        mark=fnum(p.get("markPx")), last=fnum(p.get("last")), mgnMode=p.get("mgnMode"),
                        posSide=ps, posId=str(p.get("posId") or ""), cTime=int(fnum(p.get("cTime"), 0) or 0)))
    return out


def fetch_algos(api, inst=None):
    algos = []
    for ot in ("conditional", "oco"):
        path = "/api/v5/trade/orders-algo-pending?instType=SWAP&ordType=" + ot
        if inst:
            path += "&instId=" + inst
        for a in api.data(path):
            algos.append(dict(instId=a.get("instId"), algoId=str(a.get("algoId") or ""),
                              algoClOrdId=str(a.get("algoClOrdId") or ""), ordType=a.get("ordType"),
                              side=a.get("side"), posSide=a.get("posSide"),
                              sl=fnum(a.get("slTriggerPx")), tp=fnum(a.get("tpTriggerPx")),
                              cTime=int(fnum(a.get("cTime"), 0) or 0)))
    return algos


def fetch_orders(api):
    orders, seen = [], set()
    for p in ("/api/v5/trade/orders-history?instType=SWAP&limit=100",
              "/api/v5/trade/orders-history-archive?instType=SWAP&limit=100"):
        try:
            for o in api.data(p):
                k = o.get("ordId")
                if k in seen:
                    continue
                seen.add(k)
                orders.append(o)
        except Exception:
            pass
    return orders


def strategy_from_clord(cl):
    cl = str(cl or "").lower()
    for pre, name in (("cdx", "codex"), ("gmn", "gemini"), ("v5", "v5")):
        if cl.startswith(pre):
            return name
    return None


def find_opening_order(orders, p):
    """Latest filled non-reduce order in the opening direction created at/before the position."""
    open_side = "buy" if p["side"] == "long" else "sell"
    cands = []
    for o in orders:
        if o.get("instId") != p["instId"] or o.get("state") != "filled":
            continue
        if str(o.get("reduceOnly")).lower() == "true" or o.get("side") != open_side:
            continue
        ct = int(o.get("cTime") or 0)
        if p.get("cTime") and ct > p["cTime"] + 120000:
            continue
        cands.append((int(o.get("uTime") or ct), o))
    cands.sort(key=lambda x: x[0])
    return cands[-1][1] if cands else None


def attached_sl(order):
    if not order:
        return None
    for a in order.get("attachAlgoOrds") or []:
        v = fnum(a.get("slTriggerPx"))
        if v:
            return v
    return fnum(order.get("slTriggerPx"))


def peak_price_since(api, inst, side, since_ms, mark, last, cached_peak=None, now_ms=None):
    """Best favourable price since since_ms using 1m candles (paginates past 300 bars)."""
    best = cached_peak
    for px in (mark, last):
        if px:
            best = px if best is None else (max(best, px) if side == "long" else min(best, px))
    now_ms = now_ms or int(time.time() * 1000)
    try:
        rows = list(api.pub("/api/v5/market/candles?instId=%s&bar=1m&limit=300" % inst))
        pages = 0
        while rows and since_ms and pages < 30:
            oldest = min(int(c[0]) for c in rows)
            if oldest <= since_ms or (now_ms - since_ms) < 290 * 60000 and pages == 0:
                break
            more = api.pub("/api/v5/market/history-candles?instId=%s&bar=1m&limit=100&after=%d" % (inst, oldest))
            if not more:
                break
            rows.extend(more)
            pages += 1
        for c in rows:
            ts = int(c[0])
            if since_ms and ts + 60000 < since_ms:
                continue
            v = float(c[2]) if side == "long" else float(c[3])
            best = v if best is None else (max(best, v) if side == "long" else min(best, v))
    except Exception:
        pass
    return best


def tick_for(api, inst):
    try:
        return fnum(api.pub("/api/v5/public/instruments?instType=SWAP&instId=" + inst)[0].get("tickSz"), 0.0)
    except Exception:
        return 0.0


def closing_algos(algos, p):
    close_side = "sell" if p["side"] == "long" else "buy"
    return [a for a in algos if a["instId"] == p["instId"] and a["sl"] is not None
            and (a.get("side") in (None, "", close_side))]


def tightest(sls, side):
    sls = [s for s in sls if s is not None]
    if not sls:
        return None
    return max(sls) if side == "long" else min(sls)


# ---------------------------------------------------------------- main pass
def run(dry_run=True, api=None, state_path=STATE_PATH, save_state=None):
    api = api or OKX()
    if save_state is None:
        save_state = not dry_run
    report = {"ok": True, "dry_run": dry_run, "ts_tpe": tpe_str(), "venue": "OKX mainnet",
              "open_positions": 0, "bot_positions": [], "skipped_manual": [], "moves": [], "errors": []}
    if not api.has_keys:
        report.update(ok=False, skipped="OKX secrets not configured")
        return report
    st = load_json(state_path, {}) or {}
    tracked = st.setdefault("positions", {})
    positions = fetch_positions(api)
    report["open_positions"] = len(positions)
    live_keys = set()
    if positions:
        orders = fetch_orders(api)
        algos = fetch_algos(api)
    for p in positions:
        inst = p["instId"]
        opening = find_opening_order(orders, p)
        strat = strategy_from_clord(opening.get("clOrdId")) if opening else None
        if strat is None:
            report["skipped_manual"].append(inst)
            continue
        key = inst + "|" + p["posId"] + "|" + str(p["cTime"])
        live_keys.add(key)
        rec = dict(tracked.get(key) or {})
        d = 1 if p["side"] == "long" else -1
        mine = closing_algos(algos, p)
        cur_sl = tightest([a["sl"] for a in mine], p["side"])
        entry = p["entry"]
        # original SL
        orig_sl, orig_src = None, None
        att = attached_sl(opening)
        if att and entry and d * (entry - att) > 0:
            orig_sl, orig_src = att, "opening_order_attached_sl"
        elif rec.get("original_sl"):
            orig_sl, orig_src = float(rec["original_sl"]), "cached_state"
        elif cur_sl is not None and entry and d * (entry - cur_sl) > 0:
            orig_sl, orig_src = cur_sl, "current_exchange_sl"
        item = {"instId": inst, "side": p["side"], "strategy": strat, "entry": entry, "mark": p["mark"],
                "current_sl": cur_sl, "original_sl": orig_sl, "original_sl_source": orig_src,
                "open_clOrdId": opening.get("clOrdId"), "mgnMode": p.get("mgnMode"),
                "sl_algos": len(mine)}
        report["bot_positions"].append(item)
        if p.get("mgnMode") != "isolated":
            item["note"] = "not isolated margin; skipped"
            continue
        if not orig_sl or not entry:
            item["note"] = "original SL unknown; not trailing"
            continue
        r_dist = abs(entry - float(orig_sl))
        best_px = peak_price_since(api, inst, p["side"], p["cTime"], p["mark"], p["last"], rec.get("peak_px"))
        peak_r = d * (best_px - entry) / r_dist if best_px and r_dist > 0 else 0.0
        price = p["mark"] or p["last"]
        tick = tick_for(api, inst)
        res = compute_target(p["side"], entry, float(orig_sl), peak_r, price, cur_sl, tick)
        item.update(peak_px=best_px, peak_r=round(peak_r, 3), R=r_dist, lock_r=res["lock_r"],
                    target_sl=res["target"], reason=res["reason"])
        rec.update(instId=inst, side=p["side"], strategy=strat, entry=entry, original_sl=float(orig_sl),
                   original_sl_source=orig_src, R=r_dist, peak_px=best_px, peak_r=round(peak_r, 4),
                   current_sl=cur_sl, updated_tpe=tpe_str())
        tracked[key] = rec
        if res["target"] is None:
            continue
        new_sl_str = fmt_px(res["target"], tick)
        mv = {"instId": inst, "strategy": strat, "side": p["side"], "old_sl": cur_sl, "new_sl": new_sl_str,
              "peak_r": round(peak_r, 3), "reason": res["reason"]}
        report["moves"].append(mv)
        if dry_run:
            mv["action"] = "would_move_sl"
            continue
        if len(mine) != 1:
            mv["action"] = "skip_not_exactly_one_sl_algo"
            continue
        # re-read live SL right before amending so we never fight the local daemon
        fresh = closing_algos(fetch_algos(api, inst), p)
        live = tightest([a["sl"] for a in fresh], p["side"])
        if len(fresh) != 1:
            mv["action"] = "skip_not_exactly_one_sl_algo"
            continue
        if live is not None and ((d == 1 and float(new_sl_str) <= live) or (d == -1 and float(new_sl_str) >= live)):
            mv["action"] = "skip_live_sl_tighter"
            mv["live_sl"] = live
            continue
        r = api.req("POST", "/api/v5/trade/amend-algos", {
            "instId": inst, "algoId": fresh[0]["algoId"], "newSlTriggerPx": new_sl_str, "newSlOrdPx": "-1"})
        ok = isinstance(r, dict) and str(r.get("code")) == "0"
        if ok:
            for row in r.get("data") or []:
                if str(row.get("sCode", "0")) != "0":
                    ok = False
        mv["action"] = "amended_sl" if ok else "amend_failed"
        mv["algoId"] = fresh[0]["algoId"]
        mv["tp_unchanged"] = fresh[0].get("tp")
        if not ok:
            mv["resp_code"] = (r or {}).get("code") if isinstance(r, dict) else None
            mv["resp_msg"] = str((r or {}).get("msg") if isinstance(r, dict) else r)[:200]
            report["errors"].append("amend failed " + inst)
        else:
            rec["current_sl"] = res["target"]
            rec["last_move_tpe"] = tpe_str()
    if save_state:
        for k in list(tracked):
            if k not in live_keys:
                tracked.pop(k, None)
        st["last_run_tpe"] = tpe_str()
        save_json_atomic(state_path, st)
    if report["errors"]:
        report["ok"] = False
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--strict", action="store_true", help="exit 1 on error")
    a = ap.parse_args()
    try:
        rep = run(dry_run=a.dry_run)
    except Exception as e:
        rep = {"ok": False, "dry_run": a.dry_run, "ts_tpe": tpe_str(), "error": type(e).__name__ + ": " + str(e)[:300]}
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 1 if (a.strict and not rep.get("ok")) else 0


if __name__ == "__main__":
    sys.exit(main())
