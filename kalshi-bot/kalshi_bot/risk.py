"""Hard limits every order has to pass, whatever the strategy wants."""
from __future__ import annotations

import datetime as dt
import logging
import os
from dataclasses import dataclass

from .broker import Proposal
from .market import taker_fee_cents

log = logging.getLogger(__name__)


@dataclass
class RiskLimits:
    max_order_cents: int
    max_event_exposure_cents: int
    max_total_exposure_cents: int
    max_open_events: int
    daily_loss_limit_cents: int
    min_cash_cents: int
    kill_switch_file: str
    fee_rate: float = 0.07


@dataclass
class RiskState:
    cash_cents: int
    exposure_by_event: dict[str, int]
    realized_today_cents: int

    @property
    def total_exposure(self) -> int:
        return sum(self.exposure_by_event.values())


class RiskManager:
    def __init__(self, limits: RiskLimits):
        self.limits = limits

    def halted(self, state: RiskState) -> str | None:
        L = self.limits
        if L.kill_switch_file and os.path.exists(L.kill_switch_file):
            return f"kill switch file {L.kill_switch_file} exists"
        if state.realized_today_cents <= -L.daily_loss_limit_cents:
            return f"daily loss limit hit ({state.realized_today_cents / 100:.2f} USD)"
        if state.cash_cents <= L.min_cash_cents:
            return "cash below minimum"
        return None

    def size(self, p: Proposal, state: RiskState) -> int:
        """Largest count <= p.count that respects every limit (0 = reject)."""
        L = self.limits
        if self.halted(state):
            return 0
        held = state.exposure_by_event.get(p.event_ticker, 0)
        if held == 0 and len(state.exposure_by_event) >= L.max_open_events:
            return 0
        budget = min(
            L.max_order_cents,
            L.max_event_exposure_cents - held,
            L.max_total_exposure_cents - state.total_exposure,
            state.cash_cents - L.min_cash_cents,
        )
        count = p.count
        while count > 0 and count * p.price_cents + taker_fee_cents(count, p.price_cents, L.fee_rate) > budget:
            count -= 1
        return count

    def apply_fill(self, state: RiskState, event_ticker: str, cost_cents: int) -> None:
        state.cash_cents -= cost_cents
        state.exposure_by_event[event_ticker] = state.exposure_by_event.get(event_ticker, 0) + cost_cents


def utc_midnight_iso() -> str:
    today = dt.datetime.now(dt.timezone.utc).date()
    return dt.datetime.combine(today, dt.time(), dt.timezone.utc).isoformat(timespec="seconds")
