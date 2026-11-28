"""Transaction costs and slippage for NSE intraday equity delivery-free trades.

Defaults follow Fyers' published intraday equity schedule:

* brokerage: Rs 20 or 0.03% of turnover per executed order, whichever is lower
* STT: 0.025% on the sell side only
* exchange transaction charge: 0.00297% of turnover
* SEBI charges: Rs 10 per crore (0.0001%)
* stamp duty: 0.003% on the buy side
* GST: 18% on brokerage + exchange charges + SEBI charges

Broker schedules change. Verify against your contract note before trusting a
backtest that is close to break-even.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Charges:
    brokerage: float
    stt: float
    exchange: float
    sebi: float
    stamp: float
    gst: float

    @property
    def total(self) -> float:
        return round(
            self.brokerage + self.stt + self.exchange + self.sebi + self.stamp + self.gst, 2
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "brokerage": round(self.brokerage, 2),
            "stt": round(self.stt, 2),
            "exchange": round(self.exchange, 2),
            "sebi": round(self.sebi, 2),
            "stamp": round(self.stamp, 2),
            "gst": round(self.gst, 2),
        }


@dataclass(frozen=True)
class CostModel:
    brokerage_pct: float = 0.0003
    brokerage_cap: float = 20.0
    stt_sell_pct: float = 0.00025
    exchange_txn_pct: float = 0.0000297
    sebi_pct: float = 0.000001
    stamp_buy_pct: float = 0.00003
    gst_pct: float = 0.18
    slippage_bps: float = 2.0

    # -- fills ------------------------------------------------------------- #
    def entry_fill(self, price: float, side: int) -> float:
        """Worse-than-mid fill: buying pays up, shorting sells lower."""
        slip = self.slippage_bps / 10_000.0
        return round(price * (1.0 + side * slip), 4)

    def exit_fill(self, price: float, side: int) -> float:
        slip = self.slippage_bps / 10_000.0
        return round(price * (1.0 - side * slip), 4)

    # -- statutory charges -------------------------------------------------- #
    def _brokerage(self, turnover: float) -> float:
        return min(turnover * self.brokerage_pct, self.brokerage_cap)

    def charges(self, buy_value: float, sell_value: float) -> Charges:
        turnover = buy_value + sell_value
        brokerage = self._brokerage(buy_value) + self._brokerage(sell_value)
        stt = sell_value * self.stt_sell_pct
        exchange = turnover * self.exchange_txn_pct
        sebi = turnover * self.sebi_pct
        stamp = buy_value * self.stamp_buy_pct
        gst = (brokerage + exchange + sebi) * self.gst_pct
        return Charges(brokerage, stt, exchange, sebi, stamp, gst)

    def round_trip(self, entry: float, exit_price: float, qty: int, side: int = 1) -> float:
        """Total charges for one completed intraday round trip."""
        buy, sell = (
            (entry * qty, exit_price * qty) if side > 0 else (exit_price * qty, entry * qty)
        )
        return self.charges(buy, sell).total
