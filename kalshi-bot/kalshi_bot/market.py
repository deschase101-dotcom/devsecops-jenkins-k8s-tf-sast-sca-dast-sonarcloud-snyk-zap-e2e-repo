"""Parsing helpers for Kalshi payloads plus the fee model.

Kalshi has been adding fixed-point ``*_dollars`` / ``*_fp`` variants next to the
older integer-cent fields, so every reader here accepts either form.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


def _to_cents(value) -> int | None:
    if value is None or value == "":
        return None
    return int(round(float(value) * 100))


def cents(d: dict, name: str) -> int | None:
    """Read a price in cents from ``name`` or ``name_dollars``."""
    v = d.get(name)
    if v is not None and v != "":
        return int(round(float(v)))
    return _to_cents(d.get(f"{name}_dollars"))


def quantity(d: dict, name: str) -> int:
    v = d.get(name)
    if v is None:
        v = d.get(f"{name}_fp")
    return int(float(v)) if v not in (None, "") else 0


@dataclass
class Orderbook:
    """Kalshi books list *bids* only. A YES ask is the complement of the best NO bid."""

    yes_bids: list[tuple[int, int]] = field(default_factory=list)  # (price_cents, qty)
    no_bids: list[tuple[int, int]] = field(default_factory=list)

    @staticmethod
    def _best(levels):
        return max(levels, key=lambda lv: lv[0]) if levels else None

    def best_ask(self, side: str) -> tuple[int, int] | None:
        """(price, qty) you pay to BUY ``side`` right now."""
        opposite = self.no_bids if side == "yes" else self.yes_bids
        best = self._best(opposite)
        return (100 - best[0], best[1]) if best else None

    def best_bid(self, side: str) -> tuple[int, int] | None:
        return self._best(self.yes_bids if side == "yes" else self.no_bids)


def _levels(raw, dollars: bool) -> list[tuple[int, int]]:
    out = []
    for level in raw or []:
        price, qty = level[0], level[1]
        p = _to_cents(price) if dollars else int(round(float(price)))
        q = int(float(qty))
        if p is not None and 1 <= p <= 99 and q > 0:
            out.append((p, q))
    return out


def parse_orderbook(resp: dict) -> Orderbook:
    ob = resp.get("orderbook") or resp.get("orderbook_fp") or resp
    if ob.get("yes") is not None or ob.get("no") is not None:
        return Orderbook(_levels(ob.get("yes"), False), _levels(ob.get("no"), False))
    return Orderbook(_levels(ob.get("yes_dollars"), True), _levels(ob.get("no_dollars"), True))


def taker_fee_cents(count: int, price_cents: int, rate: float = 0.07) -> int:
    """Kalshi trading fee: ceil(rate * C * P * (1 - P)) rounded up to the next cent."""
    p = price_cents / 100.0
    raw = rate * count * p * (1 - p) * 100  # in cents
    return int(math.ceil(round(raw, 6)))


def market_result(market: dict) -> str | None:
    """'yes' / 'no' once a market has settled, else None."""
    status = (market.get("status") or "").lower()
    result = (market.get("result") or "").lower()
    if result in ("yes", "no") and status in ("settled", "finalized", "determined", "closed", ""):
        return result
    return None
