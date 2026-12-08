"""Execution: a paper broker that fills against the real live order book, and a live broker."""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from .client import KalshiClient, KalshiError
from .ledger import Ledger
from .market import cents, market_result, parse_orderbook, quantity, taker_fee_cents

log = logging.getLogger(__name__)


@dataclass
class Proposal:
    ticker: str
    event_ticker: str
    side: str            # yes | no
    price_cents: int     # limit price (= best ask when proposed)
    count: int
    model_prob: float    # model probability that ``side`` wins
    edge: float          # per-contract edge after fees, in probability units
    label: str           # human readable, e.g. "NBA Celtics @ Hawks: YES Celtics"

    @property
    def max_cost_cents(self) -> int:
        return self.count * self.price_cents


@dataclass
class Fill:
    count: int
    price_cents: int
    fee_cents: int
    order_id: str | None = None


class Broker:
    mode = "base"

    def __init__(self, client: KalshiClient, ledger: Ledger, fee_rate: float = 0.07):
        self.client = client
        self.ledger = ledger
        self.fee_rate = fee_rate

    def cash_cents(self) -> int:
        raise NotImplementedError

    def execute(self, p: Proposal) -> Fill | None:
        raise NotImplementedError

    def buy(self, p: Proposal) -> Fill | None:
        fill = self.execute(p)
        if fill and fill.count > 0:
            self.ledger.record_trade(mode=self.mode, ticker=p.ticker, event_ticker=p.event_ticker, side=p.side,
                                     count=fill.count, price_cents=fill.price_cents, fee_cents=fill.fee_cents,
                                     model_prob=p.model_prob, edge=p.edge, label=p.label, order_id=fill.order_id)
            log.info("FILLED %s x%d @ %dc (+%dc fee) | %s | p=%.3f edge=%.3f",
                     p.side.upper(), fill.count, fill.price_cents, fill.fee_cents, p.label, p.model_prob, p.edge)
            return fill
        log.info("no fill for %s", p.label)
        return None

    def settle(self) -> int:
        """Book results for any market we hold that has settled. Returns cents paid out."""
        paid = 0
        for ticker in sorted({row["ticker"] for row in self.ledger.open_trades()}):
            try:
                market = self.client.get_market(ticker)
            except KalshiError as exc:
                log.warning("could not check settlement of %s: %s", ticker, exc)
                continue
            result = market_result(market)
            if result:
                payout = self.ledger.settle_ticker(ticker, result)
                paid += payout
                log.info("SETTLED %s -> %s, payout %dc", ticker, result.upper(), payout)
        return paid


class PaperBroker(Broker):
    """Simulates an immediate-or-cancel limit buy against the live order book."""

    mode = "paper"

    def __init__(self, client: KalshiClient, ledger: Ledger, bankroll_cents: int, fee_rate: float = 0.07):
        super().__init__(client, ledger, fee_rate)
        self.bankroll_cents = bankroll_cents

    def cash_cents(self) -> int:
        return self.bankroll_cents - self.ledger.total_spent() + self.ledger.total_payout()

    def execute(self, p: Proposal) -> Fill | None:
        book = parse_orderbook(self.client.get_orderbook(p.ticker, depth=20))
        opposite = book.no_bids if p.side == "yes" else book.yes_bids
        # Each opposite bid at price b is a sell offer of our side at 100-b.
        asks = sorted((100 - b, q) for b, q in opposite)
        remaining, filled, notional = p.count, 0, 0
        for price, qty in asks:
            if price > p.price_cents or remaining == 0:
                break
            take = min(qty, remaining)
            filled += take
            notional += take * price
            remaining -= take
        if not filled:
            return None
        avg = round(notional / filled)
        return Fill(filled, avg, taker_fee_cents(filled, avg, self.fee_rate), order_id=f"paper-{uuid.uuid4()}")


class LiveBroker(Broker):
    mode = "live"

    def __init__(self, client: KalshiClient, ledger: Ledger, fee_rate: float = 0.07,
                 time_in_force: str | None = "immediate_or_cancel"):
        super().__init__(client, ledger, fee_rate)
        self.time_in_force = time_in_force or None

    def cash_cents(self) -> int:
        return cents(self.client.get_balance(), "balance") or 0

    def execute(self, p: Proposal) -> Fill | None:
        order = self.client.create_order(ticker=p.ticker, side=p.side, action="buy", count=p.count,
                                         price_cents=p.price_cents, time_in_force=self.time_in_force)
        order_id = order.get("order_id")
        status = (order.get("status") or "").lower()
        if status == "resting" and order_id:
            # Should not happen with IOC, but never leave stray orders behind.
            try:
                self.client.cancel_order(order_id)
            except KalshiError as exc:
                log.error("could not cancel resting order %s: %s", order_id, exc)
            order = self.client.get_order(order_id) or order
        filled = quantity(order, "fill_count")
        if not filled:
            initial = quantity(order, "initial_count") or p.count
            filled = max(0, initial - quantity(order, "remaining_count")) if status in ("executed", "canceled") else 0
        if not filled:
            return None
        cost = cents(order, "taker_fill_cost") or 0
        avg = round(cost / filled) if cost else p.price_cents
        fee = cents(order, "taker_fees")
        if fee is None:
            fee = taker_fee_cents(filled, avg, self.fee_rate)
        return Fill(filled, avg, fee, order_id=order_id)
