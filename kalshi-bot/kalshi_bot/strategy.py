"""Value strategy: buy a Kalshi game contract when the ProScore model says it is underpriced.

For every open game event in the configured series it

1. matches the event to a ProScore prediction (same teams, same date),
2. maps each market (home / tie / away) to a model probability,
3. computes edge = model probability - (ask + fee) for buying YES and for buying NO,
4. keeps the single best side per event if the edge clears MIN_EDGE,
5. confirms the price and depth against the live order book, and
6. sizes the stake with fractional Kelly.

It never trades a game that has started or starts within MIN_MINUTES_BEFORE_START, because the
model is pre-match and in-play prices move faster than it can.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
from collections import defaultdict
from dataclasses import dataclass

from .broker import Proposal
from .client import KalshiClient, KalshiError
from .config import Config
from .market import cents, parse_orderbook
from .predictions import Game, is_draw_label, match_game, outcome_for_label

log = logging.getLogger(__name__)


def _ts(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _label(m: dict) -> str:
    return (m.get("yes_sub_title") or m.get("subtitle") or "").strip()


def all_in_edge(prob: float, price_cents: int, fee_rate: float) -> float:
    c = price_cents / 100
    return prob - c - fee_rate * c * (1 - c)


def kelly_count(prob: float, price_cents: int, fee_rate: float, bankroll_cents: int, fraction: float) -> int:
    c = price_cents / 100
    c_all_in = c + fee_rate * c * (1 - c)
    if c_all_in >= 1 or prob <= c_all_in:
        return 0
    f = (prob - c_all_in) / (1 - c_all_in)
    stake = bankroll_cents * fraction * f
    return int(math.floor(stake / (c_all_in * 100)))


@dataclass
class Candidate:
    market: dict
    side: str
    prob: float
    ask: int
    edge: float
    outcome: str


class ValueStrategy:
    def __init__(self, cfg: Config, client: KalshiClient):
        self.cfg = cfg
        self.client = client

    # ------------------------------------------------------------------
    def fetch_events(self) -> list[tuple[str, str, list[dict]]]:
        """[(sport, event_ticker, markets)] for every open event in the configured series."""
        out = []
        for sport, series in self.cfg.series:
            try:
                markets = list(self.client.iter_markets(series_ticker=series, status="open"))
            except KalshiError as exc:
                log.warning("could not list series %s: %s", series, exc)
                continue
            groups: dict[str, list[dict]] = defaultdict(list)
            for m in markets:
                groups[m.get("event_ticker") or m["ticker"]].append(m)
            log.debug("series %s: %d markets in %d events", series, len(markets), len(groups))
            out.extend((sport, ev, ms) for ev, ms in groups.items())
        return out

    def evaluate_event(self, sport: str, markets: list[dict], games: list[Game],
                       now: dt.datetime) -> tuple[Game | None, Candidate | None]:
        labels = [_label(m) for m in markets]
        teams = [lb for lb in labels if lb and not is_draw_label(lb)]
        when = _ts(markets[0].get("expected_expiration_time")) or _ts(markets[0].get("occurrence_datetime"))
        game = match_game(teams, when, sport, games)
        if game is None:
            return None, None
        expected_markets = 3 if game.p_draw is not None else 2
        if len(markets) != expected_markets:
            return game, None
        if game.kickoff is None or (game.kickoff - now).total_seconds() < self.cfg.min_minutes_before_start * 60:
            return game, None
        best: Candidate | None = None
        for m in markets:
            outcome = outcome_for_label(_label(m), game)
            if outcome is None:
                return game, None  # can't map every market -> don't trust the match
            p_yes = game.prob(outcome)
            if p_yes is None:
                return game, None
            yes_ask = cents(m, "yes_ask")
            no_ask = cents(m, "no_ask")
            if no_ask is None and cents(m, "yes_bid"):
                no_ask = 100 - cents(m, "yes_bid")
            for side, prob, ask in (("yes", p_yes, yes_ask), ("no", 1 - p_yes, no_ask)):
                if not ask or not self.cfg.min_price_cents <= ask <= self.cfg.max_price_cents:
                    continue
                if prob < self.cfg.min_prob:
                    continue
                edge = all_in_edge(prob, ask, self.cfg.fee_rate)
                if best is None or edge > best.edge:
                    best = Candidate(m, side, prob, ask, edge, outcome)
        if best is None or best.edge < self.cfg.min_edge:
            return game, None
        return game, best

    def propose(self, cand: Candidate, game: Game, bankroll_cents: int) -> Proposal | None:
        """Re-check the candidate against the live order book and size it."""
        m = cand.market
        try:
            book = parse_orderbook(self.client.get_orderbook(m["ticker"]))
        except KalshiError as exc:
            log.warning("orderbook %s: %s", m["ticker"], exc)
            return None
        top = book.best_ask(cand.side)
        if not top:
            return None
        ask, depth = top
        if not self.cfg.min_price_cents <= ask <= self.cfg.max_price_cents:
            return None
        edge = all_in_edge(cand.prob, ask, self.cfg.fee_rate)
        if edge < self.cfg.min_edge:
            return None
        count = min(depth, kelly_count(cand.prob, ask, self.cfg.fee_rate, bankroll_cents, self.cfg.kelly_fraction))
        if count < 1:
            return None
        pick = {"home": game.home, "away": game.away, "draw": "Draw"}[cand.outcome]
        label = (f"{game.league} {game.home} v {game.away}: {cand.side.upper()} '{_label(m)}' "
                 f"(model {pick} {game.prob(cand.outcome):.0%})")
        return Proposal(m["ticker"], m.get("event_ticker") or m["ticker"], cand.side, ask, count,
                        cand.prob, edge, label)

    def scan(self, games: list[Game], held_events: set[str], bankroll_cents: int,
             now: dt.datetime | None = None) -> tuple[list[Proposal], dict]:
        now = now or dt.datetime.now(dt.timezone.utc)
        stats = {"events": 0, "matched": 0, "candidates": 0, "proposals": 0}
        candidates = []
        for sport, event, markets in self.fetch_events():
            stats["events"] += 1
            if event in held_events:
                continue
            game, cand = self.evaluate_event(sport, markets, games, now)
            stats["matched"] += game is not None
            if cand:
                candidates.append((cand, game))
        stats["candidates"] = len(candidates)
        proposals = []
        for cand, game in sorted(candidates, key=lambda cg: -cg[0].edge):
            p = self.propose(cand, game, bankroll_cents)
            if p:
                proposals.append(p)
        stats["proposals"] = len(proposals)
        return proposals, stats
