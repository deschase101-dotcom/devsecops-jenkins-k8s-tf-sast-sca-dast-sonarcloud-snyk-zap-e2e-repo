"""The 24/7 loop: settle -> refresh predictions -> scan -> risk check -> trade -> snapshot."""
from __future__ import annotations

import json
import logging
import signal
import threading
import time

from .broker import Broker, LiveBroker, PaperBroker
from .client import KalshiClient, load_private_key
from .config import Config
from .ledger import Ledger, now_iso
from .predictions import games_from_predictions, load_predictions, predictions_age_hours
from .risk import RiskLimits, RiskManager, RiskState, utc_midnight_iso
from .strategy import ValueStrategy

log = logging.getLogger(__name__)


def make_client(cfg: Config) -> KalshiClient:
    key = None
    if cfg.api_key_id and (cfg.private_key_path or cfg.private_key_pem):
        key = load_private_key(cfg.private_key_path or None, cfg.private_key_pem or None)
    return KalshiClient(cfg.base_url, cfg.api_key_id or None, key)


class Bot:
    def __init__(self, cfg: Config, client: KalshiClient | None = None, ledger: Ledger | None = None):
        cfg.validate()
        self.cfg = cfg
        self.client = client or make_client(cfg)
        self.ledger = ledger or Ledger(cfg.db_path)
        if cfg.mode == "live":
            self.broker: Broker = LiveBroker(self.client, self.ledger, cfg.fee_rate, cfg.time_in_force)
        else:
            self.broker = PaperBroker(self.client, self.ledger, cfg.paper_bankroll_cents, cfg.fee_rate)
        self.risk = RiskManager(RiskLimits(
            cfg.max_order_cents, cfg.max_event_exposure_cents, cfg.max_total_exposure_cents,
            cfg.max_open_events, cfg.daily_loss_limit_cents, cfg.min_cash_cents, cfg.kill_switch_file,
            cfg.fee_rate))
        self.strategy = ValueStrategy(cfg, self.client)
        self._stop = threading.Event()

    def stop(self, *_):
        log.info("stop requested")
        self._stop.set()
        cancel = getattr(self.client, "cancel", None)
        if cancel is not None:
            cancel.set()

    def state(self) -> RiskState:
        return RiskState(self.broker.cash_cents(), self.ledger.open_exposure_by_event(),
                         self.ledger.realized_pnl(utc_midnight_iso()))

    def tick(self, trade: bool = True) -> dict:
        self.broker.settle()
        st = self.state()
        summary = {"cash": st.cash_cents, "exposure": st.total_exposure, "trades": 0}

        data = load_predictions(self.cfg.predictions_source)
        age = predictions_age_hours(data)
        if age > self.cfg.max_predictions_age_h:
            log.warning("predictions are %.1fh old (limit %.0fh); not trading", age, self.cfg.max_predictions_age_h)
            self.ledger.snapshot(st.cash_cents, st.total_exposure)
            self.ledger.set("last_tick", now_iso())
            return summary | {"skipped": "stale predictions"}
        games = games_from_predictions(data)

        halted = self.risk.halted(st)
        bankroll = st.cash_cents + st.total_exposure
        proposals, stats = self.strategy.scan(games, self.ledger.traded_events(), bankroll)
        summary |= stats | {"games": len(games)}
        self.ledger.set("last_scan", json.dumps(summary | {"ts": now_iso()}))
        log.info("scan: %d upcoming games, %d Kalshi events, %d matched, %d with edge, %d tradeable",
                 len(games), stats["events"], stats["matched"], stats["candidates"], stats["proposals"])

        for p in proposals:
            if not trade or self._stop.is_set():
                log.info("[scan only] %s x%d @ %dc edge %.3f | %s", p.side.upper(), p.count, p.price_cents,
                         p.edge, p.label)
                continue
            if halted:
                log.warning("trading halted: %s", halted)
                break
            count = self.risk.size(p, st)
            if count < 1:
                log.info("risk limits leave no room for %s", p.label)
                continue
            p.count = count
            try:
                fill = self.broker.buy(p)
            except Exception as exc:  # one bad order must not kill the loop
                log.error("order failed for %s: %s", p.label, exc)
                continue
            if fill:
                self.risk.apply_fill(st, p.event_ticker, fill.count * fill.price_cents + fill.fee_cents)
                summary["trades"] += 1
            halted = self.risk.halted(st)

        st = self.state()
        self.ledger.snapshot(st.cash_cents, st.total_exposure)
        self.ledger.set("last_tick", now_iso())
        return summary | {"cash": st.cash_cents, "exposure": st.total_exposure}

    def run_forever(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGBREAK", None)):
            if sig is not None:
                try:
                    signal.signal(sig, self.stop)
                except (ValueError, OSError):
                    pass
        log.info("bot started: mode=%s env=%s poll=%ss db=%s", self.cfg.mode, self.cfg.env,
                 self.cfg.poll_seconds, self.cfg.db_path)
        failures = 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                s = self.tick()
                failures = 0
                log.info("tick done: cash $%.2f, exposure $%.2f, new trades %d",
                         s["cash"] / 100, s["exposure"] / 100, s["trades"])
            except Exception:
                failures += 1
                log.exception("tick failed (%d in a row)", failures)
            delay = self.cfg.poll_seconds if failures == 0 else min(1800, 30 * 2 ** min(failures, 6))
            self._stop.wait(max(1.0, delay - (time.monotonic() - started)))
        self.ledger.close()
        log.info("bot stopped")
