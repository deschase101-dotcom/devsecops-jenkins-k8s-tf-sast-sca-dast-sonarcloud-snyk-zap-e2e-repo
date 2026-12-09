import base64
import datetime as dt
import json

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from kalshi_bot.bot import Bot
from kalshi_bot.broker import PaperBroker, Proposal
from kalshi_bot.client import KalshiClient, sign_request
from kalshi_bot.config import Config
from kalshi_bot.ledger import Ledger
from kalshi_bot.market import cents, market_result, parse_orderbook, taker_fee_cents
from kalshi_bot.predictions import games_from_predictions, match_game, name_score, outcome_for_label, parse_kickoff
from kalshi_bot.risk import RiskLimits, RiskManager, RiskState
from kalshi_bot.strategy import all_in_edge, kelly_count

UTC = dt.timezone.utc
NOW = dt.datetime.now(UTC)


# --------------------------------------------------------------- signing
def test_signature_verifies_with_public_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sig = sign_request(key, 1700000000000, "get", "/trade-api/v2/portfolio/balance")
    key.public_key().verify(
        base64.b64decode(sig), b"1700000000000GET/trade-api/v2/portfolio/balance",
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())


def test_auth_headers_sign_full_path_without_query():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    c = KalshiClient("https://demo-api.kalshi.co/trade-api/v2", "kid", key)
    h = c._auth_headers("GET", "/portfolio/orders?status=resting")
    msg = f"{h['KALSHI-ACCESS-TIMESTAMP']}GET/trade-api/v2/portfolio/orders".encode()
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg,
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                            hashes.SHA256())
    assert h["KALSHI-ACCESS-KEY"] == "kid"


# ---------------------------------------------------------------- market
def test_fee_formula():
    assert taker_fee_cents(1, 50) == 2       # 0.07*.25 = 1.75c -> 2c
    assert taker_fee_cents(100, 50) == 175
    assert taker_fee_cents(10, 90) == 7      # 0.07*10*.09 = 6.3c -> 7c


def test_orderbook_cents_and_dollars():
    a = parse_orderbook({"orderbook": {"yes": [[40, 10], [42, 5]], "no": [[55, 7], [50, 3]]}})
    b = parse_orderbook({"orderbook_fp": {"yes_dollars": [["0.40", "10"], ["0.42", "5"]],
                                          "no_dollars": [["0.55", "7.00"], ["0.50", "3"]]}})
    for ob in (a, b):
        assert ob.best_ask("yes") == (45, 7)
        assert ob.best_ask("no") == (58, 5)
        assert ob.best_bid("yes") == (42, 5)


def test_price_field_variants():
    assert cents({"yes_ask": 37}, "yes_ask") == 37
    assert cents({"yes_ask_dollars": "0.3700"}, "yes_ask") == 37
    assert market_result({"status": "finalized", "result": "no"}) == "no"
    assert market_result({"status": "active", "result": ""}) is None


# ----------------------------------------------------------- predictions
def test_kickoff_parsing():
    assert parse_kickoff({"kickoff": "2026-12-09T00:00:00Z"}) == dt.datetime(2026, 12, 9, tzinfo=UTC)
    assert parse_kickoff({"date": "2026-12-08", "time": "7:00 pm ET"}) == dt.datetime(2026, 12, 9, 0, tzinfo=UTC)
    assert parse_kickoff({"date": "2026-12-08", "time": "19:45"}) == dt.datetime(2026, 12, 8, 19, 45, tzinfo=UTC)
    assert parse_kickoff({"date": "2026-07-08", "time": "19:45"}) == dt.datetime(2026, 7, 8, 18, 45, tzinfo=UTC)


def test_name_matching():
    assert name_score("Man City", "Manchester City") == 1.0
    assert name_score("Celtics", "Boston Celtics") >= 0.9
    assert name_score("Barça", "Barcelona") == 1.0
    assert name_score("Arsenal", "Chelsea") < 0.75


def _ko(hours):
    t = NOW + dt.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def predictions_doc(hours=24):
    return {
        "meta": {"generated_at": NOW.isoformat()},
        "matches": [
            {"id": "E0|x|Arsenal|Chelsea", "sport": "soccer", "league": "E0", "home": "Arsenal", "away": "Chelsea",
             "kickoff": _ko(hours), "date": "2026-01-01", "result": None,
             "probs": {"1": 0.60, "X": 0.22, "2": 0.18}},
            {"id": "nba|1", "sport": "basketball", "league": "NBA", "home": "Atlanta Hawks",
             "away": "Boston Celtics", "kickoff": _ko(hours), "result": None,
             "markets": [{"code": "ML_H", "prob": 0.3, "model_prob": 0.3}, {"code": "ML_A", "prob": 0.7}]},
            {"id": "done", "sport": "soccer", "home": "A", "away": "B", "result": "1-0", "probs": {"1": .5, "2": .3}},
        ],
    }


def test_games_and_outcomes():
    games = games_from_predictions(predictions_doc())
    assert len(games) == 2
    g = match_game(["Chelsea", "Arsenal"], None, "soccer", games)
    assert g and g.home == "Arsenal"
    assert outcome_for_label("Tie", g) == "draw"
    assert outcome_for_label("Chelsea", g) == "away"
    nba = match_game(["Celtics", "Hawks"], None, "basketball", games)
    assert nba.p_draw is None and outcome_for_label("Tie", nba) is None


def test_edge_and_kelly():
    assert all_in_edge(0.60, 50, 0.07) == pytest.approx(0.60 - 0.50 - 0.0175)
    assert kelly_count(0.60, 50, 0.07, 100_00, 0.15) == 4
    assert kelly_count(0.50, 50, 0.07, 100_00, 0.15) == 0


# ------------------------------------------------------------------ risk
def test_risk_limits():
    rm = RiskManager(RiskLimits(500, 1000, 2000, 2, 2500, 500, "/nonexistent/STOP"))
    p = Proposal("T", "EV", "yes", 50, 100, 0.6, 0.08, "x")
    st = RiskState(10_000, {}, 0)
    n = rm.size(p, st)
    assert n * 50 + taker_fee_cents(n, 50) <= 500 and n == 9
    assert rm.size(p, RiskState(10_000, {"A": 100, "B": 100}, 0)) == 0          # too many events
    assert rm.size(p, RiskState(10_000, {}, -2500)) == 0                         # daily loss
    assert rm.size(p, RiskState(10_000, {"EV": 900}, 0)) == 1                    # event cap


def test_kill_switch(tmp_path):
    stop = tmp_path / "STOP"
    stop.write_text("")
    rm = RiskManager(RiskLimits(500, 1000, 2000, 5, 2500, 500, str(stop)))
    assert "kill switch" in rm.halted(RiskState(10_000, {}, 0))


# ------------------------------------------------------- fake exchange e2e
class FakeKalshi:
    authenticated = False

    def __init__(self, hours=24):
        exp = _ko(hours + 2)
        ev = "KXEPLGAME-ARSCHE"
        self.markets = {
            "KXEPLGAME-ARSCHE-ARS": {"ticker": "KXEPLGAME-ARSCHE-ARS", "event_ticker": ev, "yes_sub_title": "Arsenal",
                                     "yes_ask": 48, "yes_bid": 46, "status": "active", "result": "",
                                     "expected_expiration_time": exp},
            "KXEPLGAME-ARSCHE-TIE": {"ticker": "KXEPLGAME-ARSCHE-TIE", "event_ticker": ev, "yes_sub_title": "Tie",
                                     "yes_ask": 25, "yes_bid": 23, "status": "active", "result": "",
                                     "expected_expiration_time": exp},
            "KXEPLGAME-ARSCHE-CHE": {"ticker": "KXEPLGAME-ARSCHE-CHE", "event_ticker": ev, "yes_sub_title": "Chelsea",
                                     "yes_ask": 30, "yes_bid": 28, "status": "active", "result": "",
                                     "expected_expiration_time": exp},
        }
        self.books = {
            "KXEPLGAME-ARSCHE-ARS": {"orderbook": {"yes": [[46, 50]], "no": [[52, 3], [51, 100]]}},
        }

    def iter_markets(self, series_ticker=None, status=None, **_):
        return iter(self.markets.values()) if series_ticker == "KXEPLGAME" else iter([])

    def get_market(self, ticker):
        return self.markets[ticker]

    def get_orderbook(self, ticker, depth=10):
        return self.books.get(ticker, {"orderbook": {"yes": [], "no": []}})


def make_cfg(tmp_path, source):
    cfg = Config(mode="paper", env="demo", predictions_source=str(source), series=[("soccer", "KXEPLGAME")],
                 data_dir=str(tmp_path), kill_switch_file=str(tmp_path / "STOP"))
    return cfg


def test_end_to_end_paper(tmp_path):
    src = tmp_path / "pred.json"
    src.write_text(json.dumps(predictions_doc()))
    fake = FakeKalshi()
    cfg = make_cfg(tmp_path, src)
    bot = Bot(cfg, client=fake, ledger=Ledger(cfg.db_path))
    s = bot.tick()
    assert s["matched"] == 1 and s["trades"] == 1
    t = bot.ledger.open_trades()[0]
    # model says Arsenal 60% vs 48c ask -> buy YES Arsenal, filling 3 @48 then 49
    assert t["ticker"] == "KXEPLGAME-ARSCHE-ARS" and t["side"] == "yes"
    assert t["count"] * t["price_cents"] + t["fee_cents"] <= cfg.max_order_cents

    # second tick: already hold the event -> no new trade
    assert bot.tick()["trades"] == 0

    # settle: Arsenal wins
    fake.markets["KXEPLGAME-ARSCHE-ARS"] |= {"status": "finalized", "result": "yes"}
    cash_before = bot.broker.cash_cents()
    bot.tick()
    assert bot.ledger.open_trades() == []
    assert bot.broker.cash_cents() == cash_before + t["count"] * 100


def test_no_trade_close_to_kickoff(tmp_path):
    src = tmp_path / "pred.json"
    src.write_text(json.dumps(predictions_doc(hours=0.2)))
    cfg = make_cfg(tmp_path, src)
    bot = Bot(cfg, client=FakeKalshi(hours=0.2), ledger=Ledger(cfg.db_path))
    assert bot.tick()["trades"] == 0


def test_stale_predictions_block_trading(tmp_path):
    doc = predictions_doc()
    doc["meta"]["generated_at"] = (NOW - dt.timedelta(days=3)).isoformat()
    src = tmp_path / "pred.json"
    src.write_text(json.dumps(doc))
    cfg = make_cfg(tmp_path, src)
    bot = Bot(cfg, client=FakeKalshi(), ledger=Ledger(cfg.db_path))
    assert bot.tick()["skipped"] == "stale predictions"


def test_paper_fill_respects_limit_price(tmp_path):
    fake = FakeKalshi()
    led = Ledger(str(tmp_path / "l.sqlite"))
    br = PaperBroker(fake, led, 100_00)
    fill = br.execute(Proposal("KXEPLGAME-ARSCHE-ARS", "E", "yes", 48, 10, 0.6, 0.1, "x"))
    assert fill.count == 3 and fill.price_cents == 48       # only 3 offered at <=48c


def test_live_mode_requires_confirmation():
    with pytest.raises(ValueError):
        Config(mode="live", api_key_id="k", private_key_path="x").validate()


def test_dotenv_inline_comments(tmp_path, monkeypatch):
    from kalshi_bot.config import load_dotenv
    f = tmp_path / ".env"
    f.write_text('MIN_EDGE=0.06                 # model prob\nKALSHI_ENV=prod\nQ="a # b"\nEMPTY=\n')
    for k in ("MIN_EDGE", "KALSHI_ENV", "Q", "EMPTY"):
        monkeypatch.delenv(k, raising=False)
    load_dotenv(f)
    import os
    assert os.environ["MIN_EDGE"] == "0.06" and os.environ["KALSHI_ENV"] == "prod"
    assert os.environ["Q"] == "a # b" and os.environ["EMPTY"] == ""


def test_dashboard_renders(tmp_path):
    from kalshi_bot.dashboard import render, start_server
    import urllib.request
    src = tmp_path / "pred.json"
    src.write_text(json.dumps(predictions_doc()))
    cfg = make_cfg(tmp_path, src)
    assert "No open bets" in render(cfg)
    bot = Bot(cfg, client=FakeKalshi(), ledger=Ledger(cfg.db_path))
    bot.tick()
    page = render(cfg)
    assert "Arsenal v Chelsea" in page and "Open bets" in page and "PAPER" in page
    server = start_server(cfg, 0)
    try:
        port = server.server_address[1]
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "Arsenal v Chelsea" in body
    finally:
        server.shutdown()
