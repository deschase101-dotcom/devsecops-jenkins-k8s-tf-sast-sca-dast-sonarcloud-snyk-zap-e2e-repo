"""SQLite record of every fill, settlement and equity snapshot (paper or live)."""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    count INTEGER NOT NULL,
    price_cents INTEGER NOT NULL,
    fee_cents INTEGER NOT NULL,
    model_prob REAL,
    edge REAL,
    label TEXT,
    order_id TEXT,
    settled INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    payout_cents INTEGER,
    settled_ts TEXT
);
CREATE INDEX IF NOT EXISTS trades_open ON trades(settled, ticker);
CREATE TABLE IF NOT EXISTS equity (
    ts TEXT NOT NULL,
    cash_cents INTEGER NOT NULL,
    exposure_cents INTEGER NOT NULL,
    realized_pnl_cents INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ----------------------------------------------------------------- kv
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def set(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                            (key, value))

    # ------------------------------------------------------------- trades
    def record_trade(self, *, mode, ticker, event_ticker, side, count, price_cents, fee_cents,
                     model_prob=None, edge=None, label=None, order_id=None) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO trades(ts, mode, ticker, event_ticker, side, count, price_cents, fee_cents,"
                " model_prob, edge, label, order_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (now_iso(), mode, ticker, event_ticker, side, count, price_cents, fee_cents,
                 model_prob, edge, label, order_id))
            return cur.lastrowid

    def open_trades(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM trades WHERE settled=0 ORDER BY id").fetchall()

    def traded_events(self) -> set[str]:
        return {r["event_ticker"] for r in self.db.execute("SELECT DISTINCT event_ticker FROM trades")}

    def all_trades(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM trades ORDER BY id").fetchall()

    def settle_ticker(self, ticker: str, result: str) -> int:
        """Mark every open trade on ``ticker`` settled. Returns total payout in cents."""
        total = 0
        with self.db:
            for row in self.db.execute("SELECT * FROM trades WHERE settled=0 AND ticker=?", (ticker,)).fetchall():
                payout = row["count"] * 100 if row["side"] == result else 0
                total += payout
                self.db.execute("UPDATE trades SET settled=1, result=?, payout_cents=?, settled_ts=? WHERE id=?",
                                (result, payout, now_iso(), row["id"]))
        return total

    # -------------------------------------------------------------- stats
    @staticmethod
    def cost(row) -> int:
        return row["count"] * row["price_cents"] + row["fee_cents"]

    def open_exposure_by_event(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.open_trades():
            out[row["event_ticker"]] = out.get(row["event_ticker"], 0) + self.cost(row)
        return out

    def total_spent(self) -> int:
        row = self.db.execute("SELECT COALESCE(SUM(count*price_cents+fee_cents),0) s FROM trades").fetchone()
        return row["s"]

    def total_payout(self) -> int:
        row = self.db.execute("SELECT COALESCE(SUM(payout_cents),0) s FROM trades WHERE settled=1").fetchone()
        return row["s"]

    def realized_pnl(self, since_iso: str | None = None) -> int:
        q = "SELECT COALESCE(SUM(payout_cents - count*price_cents - fee_cents),0) s FROM trades WHERE settled=1"
        args: tuple = ()
        if since_iso:
            q += " AND settled_ts >= ?"
            args = (since_iso,)
        return self.db.execute(q, args).fetchone()["s"]

    def snapshot(self, cash_cents: int, exposure_cents: int) -> None:
        with self.db:
            self.db.execute("INSERT INTO equity VALUES(?,?,?,?)",
                            (now_iso(), cash_cents, exposure_cents, self.realized_pnl()))

    def equity_curve(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM equity ORDER BY ts").fetchall()
