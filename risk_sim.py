"""Portfolio risk simulation. Scanning continues while new entries are paused."""

from __future__ import annotations

from typing import Any

CORRELATED = {
    "BTC-USDT-SWAP": "majors",
    "ETH-USDT-SWAP": "majors",
    "SOL-USDT-SWAP": "alts",
    "BNB-USDT-SWAP": "alts",
    "XRP-USDT-SWAP": "alts",
    "DOGE-USDT-SWAP": "alts",
}


class RiskBook:
    def __init__(
        self,
        equity: float = 10_000.0,
        risk_frac: float = 0.005,
        daily_max_loss: float = 0.02,
        pause_after_losses: int = 3,
        pause_sec: int = 2 * 3600,
        max_positions: int = 3,
        corr_cap: int = 2,
        max_open_risk: float = 0.02,
    ) -> None:
        self.equity0 = equity
        self.equity = equity
        self.risk_frac = risk_frac
        self.daily_max_loss = daily_max_loss
        self.pause_after_losses = pause_after_losses
        self.pause_sec = pause_sec
        self.max_positions = max_positions
        self.corr_cap = corr_cap
        self.max_open_risk = max_open_risk
        self.open: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        self.day_pnl = 0.0
        self.day_key = None
        self.loss_streak = 0
        self.pause_until = 0
        self.skipped: list[dict[str, Any]] = []
        self.scans_during_pause = 0

    def _roll_day(self, ts_sec: int) -> None:
        key = ts_sec // 86400
        if self.day_key != key:
            self.day_key = key
            self.day_pnl = 0.0

    def note_scan(self, ts_sec: int) -> None:
        if ts_sec < self.pause_until:
            self.scans_during_pause += 1

    def can_enter(self, inst: str, side: str, ts_sec: int, stop_r_cash: float) -> tuple[bool, str]:
        self._roll_day(ts_sec)
        if ts_sec < self.pause_until:
            return False, "paused_after_loss_streak"
        if self.day_pnl <= -self.daily_max_loss * self.equity0:
            return False, "daily_max_loss"
        live = [p for p in self.open if p.get("open")]
        pending = [p for p in self.open if p.get("pending")]
        if len(live) + len(pending) >= self.max_positions:
            return False, "max_positions_plus_pending"
        bucket = CORRELATED.get(inst, inst)
        same = [p for p in live + pending if p.get("bucket") == bucket and p.get("side") == side]
        if len(same) >= self.corr_cap:
            return False, "correlated_same_direction_cap"
        open_risk = sum(float(p.get("risk_cash") or 0.0) for p in live + pending)
        if open_risk + stop_r_cash > self.max_open_risk * self.equity0 + 1e-9:
            return False, "total_open_risk"
        return True, "ok"

    def open_trade(self, trade: dict[str, Any]) -> None:
        trade = dict(trade)
        trade["open"] = True
        trade["pending"] = False
        trade["bucket"] = CORRELATED.get(str(trade.get("instId") or ""), str(trade.get("instId") or ""))
        self.open.append(trade)

    def close_trade(self, trade_id: str, pnl_cash: float, ts_sec: int, r_multiple: float) -> None:
        self._roll_day(ts_sec)
        for item in self.open:
            if item.get("id") == trade_id and item.get("open"):
                item["open"] = False
                item["pnl_cash"] = pnl_cash
                item["r"] = r_multiple
                self.closed.append(item)
                self.equity += pnl_cash
                self.day_pnl += pnl_cash
                if r_multiple <= 0:
                    self.loss_streak += 1
                    if self.loss_streak >= self.pause_after_losses:
                        self.pause_until = ts_sec + self.pause_sec
                else:
                    self.loss_streak = 0
                break
        self.open = [p for p in self.open if p.get("open") or p.get("pending")]

    def skip(self, reason: str, row: dict[str, Any]) -> None:
        self.skipped.append({"reason": reason, **row})
