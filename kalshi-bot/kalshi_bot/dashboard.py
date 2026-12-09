"""A small web dashboard at http://127.0.0.1:<port>, served by the running bot itself.

Only GET requests, only on localhost. The page refreshes itself every minute.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import logging
import os
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import Config
from .ledger import Ledger

log = logging.getLogger(__name__)


def _usd(c: float, sign: bool = False) -> str:
    s = f"{abs(c) / 100:,.2f}"
    if sign:
        return ("+$" if c > 0 else "−$" if c < 0 else "$") + s
    return ("−$" if c < 0 else "$") + s


def _ago(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        t = dt.datetime.fromisoformat(iso)
    except ValueError:
        return iso
    mins = int((dt.datetime.now(dt.timezone.utc) - t).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    return f"{mins // 60} h {mins % 60} min ago"


def _tail(path: Path, n: int = 40) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return list(deque(fh, maxlen=n))
    except OSError:
        return []


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#14161a;--mute:#6b7280;--line:#e5e7eb;--good:#0a7d38;--bad:#b42318;--accent:#2457d6}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--ink:#e8eaee;--mute:#9aa1ad;--line:#262a33;--good:#3ccb7f;--bad:#ff6b5e;--accent:#7aa2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 20px 60px}
header{display:flex;flex-wrap:wrap;align-items:center;gap:12px;justify-content:space-between;margin-bottom:20px}
h1{font-size:22px;margin:0}h2{font-size:16px;margin:28px 0 10px}
.pill{display:inline-block;padding:3px 10px;border-radius:99px;font-size:13px;font-weight:600;border:1px solid var(--line);background:var(--card)}
.pill.ok{color:var(--good)}.pill.warn{color:var(--bad)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.tile .k{color:var(--mute);font-size:13px}.tile .v{font-size:24px;font-weight:650;margin-top:4px;font-variant-numeric:tabular-nums}
.tile .s{color:var(--mute);font-size:12px;margin-top:2px}
.good{color:var(--good)}.bad{color:var(--bad)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:auto}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:9px 12px;text-align:left;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--mute);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}td.wrap{white-space:normal;min-width:260px}
tr:last-child td{border-bottom:0}.empty{padding:16px;color:var(--mute)}
pre{margin:0;padding:12px 14px;font:12px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;color:var(--mute)}
.note{color:var(--mute);font-size:13px;margin-top:6px}
"""


def render(cfg: Config) -> str:
    ledger = Ledger(cfg.db_path)
    try:
        trades = ledger.all_trades()
        last_tick = ledger.get("last_tick")
        scan = json.loads(ledger.get("last_scan") or "{}")
        curve = ledger.equity_curve()
    finally:
        ledger.close()

    cost = lambda t: t["count"] * t["price_cents"] + t["fee_cents"]  # noqa: E731
    open_ = [t for t in trades if not t["settled"]]
    settled = [t for t in trades if t["settled"]]
    pnl = sum(t["payout_cents"] - cost(t) for t in settled)
    staked = sum(cost(t) for t in settled)
    exp = sum(t["count"] * 100 * t["model_prob"] - cost(t) for t in settled if t["model_prob"] is not None)
    wins = sum(1 for t in settled if t["payout_cents"] > 0)
    at_risk = sum(cost(t) for t in open_)
    cash = curve[-1]["cash_cents"] if curve else (cfg.paper_bankroll_cents if cfg.mode == "paper" else 0)
    fees = sum(t["fee_cents"] for t in trades)

    fresh = False
    if last_tick:
        try:
            age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last_tick)).total_seconds()
            fresh = age < max(3 * cfg.poll_seconds, 900)
        except ValueError:
            pass
    status = ('<span class="pill ok">● Running</span>' if fresh
              else '<span class="pill warn">● Not running / waiting</span>')
    mode = ("PAPER — pretend money, no real bets" if cfg.mode == "paper"
            else "LIVE — REAL MONEY")
    cls = lambda v: "good" if v > 0 else "bad" if v < 0 else ""  # noqa: E731

    tiles = [
        ("Cash" + (" (pretend)" if cfg.mode == "paper" else ""), _usd(cash),
         f"started with {_usd(cfg.paper_bankroll_cents)}" if cfg.mode == "paper" else "Kalshi balance", ""),
        ("Open bets", str(len(open_)), f"{_usd(at_risk)} at risk", ""),
        ("Profit / loss", _usd(pnl, True),
         f"ROI {pnl / staked:+.1%} on {_usd(staked)}" if staked else "no settled bets yet", cls(pnl)),
        ("Model expected", _usd(exp, True), "compare with profit / loss", cls(exp)),
        ("Win rate", f"{wins}/{len(settled)}", f"{wins / len(settled):.0%}" if settled else "—", ""),
        ("Fees", _usd(fees), "Kalshi trading fees", ""),
    ]
    tiles_html = "".join(
        f'<div class="tile"><div class="k">{k}</div><div class="v {c}">{v}</div><div class="s">{s}</div></div>'
        for k, v, s, c in tiles)

    def row_open(t):
        return (f"<tr><td>{t['ts'][:16].replace('T', ' ')}</td><td class='wrap'>{html.escape(t['label'] or t['ticker'])}</td>"
                f"<td>{t['side'].upper()}</td><td class='num'>{t['count']}</td><td class='num'>{t['price_cents']}¢</td>"
                f"<td class='num'>{(t['model_prob'] or 0):.0%}</td><td class='num'>{_usd(cost(t))}</td></tr>")

    def row_settled(t):
        p = t["payout_cents"] - cost(t)
        return (f"<tr><td>{(t['settled_ts'] or '')[:16].replace('T', ' ')}</td>"
                f"<td class='wrap'>{html.escape(t['label'] or t['ticker'])}</td><td>{t['side'].upper()}</td>"
                f"<td>{'WON' if t['payout_cents'] else 'lost'}</td><td class='num'>{_usd(cost(t))}</td>"
                f"<td class='num {cls(p)}'>{_usd(p, True)}</td></tr>")

    open_rows = "".join(row_open(t) for t in reversed(open_))
    settled_rows = "".join(row_settled(t) for t in sorted(settled, key=lambda t: t["settled_ts"] or "", reverse=True)[:100])
    logs = html.escape("".join(_tail(Path(cfg.data_dir) / "bot.log")))
    scan_txt = (f"Last scan: {scan.get('games', '?')} upcoming games in your predictions, "
                f"{scan.get('events', '?')} games on Kalshi, {scan.get('matched', '?')} matched, "
                f"{scan.get('proposals', '?')} worth betting.") if scan else ""
    stop_note = (' <span class="pill warn">New bets paused (STOP file present)</span>'
                 if Path(cfg.kill_switch_file).exists() else "")

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="60">
<title>Kalshi bot</title><style>{CSS}</style></head><body><main>
<header><div><h1>Kalshi bot</h1><div class="note">{mode} · last check {_ago(last_tick)}</div></div>
<div>{status}{stop_note}</div></header>
<div class="tiles">{tiles_html}</div>
<p class="note">{scan_txt} If “Profit / loss” keeps falling far below “Model expected” after 100+ settled bets,
the model is overconfident — don't switch to real money.</p>
<h2>Open bets</h2><div class="card">{"<table><tr><th>Placed</th><th>Bet</th><th>Side</th><th class='num'>Contracts</th><th class='num'>Price</th><th class='num'>Model</th><th class='num'>Cost</th></tr>" + open_rows + "</table>" if open_ else '<div class="empty">No open bets.</div>'}</div>
<h2>Settled bets</h2><div class="card">{"<table><tr><th>Settled</th><th>Bet</th><th>Side</th><th>Result</th><th class='num'>Cost</th><th class='num'>Profit</th></tr>" + settled_rows + "</table>" if settled else '<div class="empty">Nothing settled yet — games settle a few hours after they finish.</div>'}</div>
<h2>Activity log</h2><div class="card"><pre>{logs or "No activity yet."}</pre></div>
<p class="note">This page refreshes every minute. Close the browser tab whenever you like — the bot keeps running.</p>
</main></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    cfg: Config

    def do_GET(self):  # noqa: N802
        if self.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        try:
            body = render(self.cfg).encode()
            code = 200
        except Exception as exc:  # never let the dashboard crash the bot
            log.exception("dashboard render failed")
            body, code = f"dashboard error: {html.escape(str(exc))}".encode(), 500
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep the bot log clean
        pass


def start_server(cfg: Config, port: int) -> ThreadingHTTPServer:
    """Bind 127.0.0.1:port (raises OSError if taken, which means the bot is already running)."""
    handler = type("Handler", (_Handler,), {"cfg": cfg})
    server_cls = type("Server", (ThreadingHTTPServer,), {
        # On Windows SO_REUSEADDR would let a second copy bind the same port; we rely on the
        # bind failing to detect "already running".
        "allow_reuse_address": os.name != "nt",
    })
    server = server_cls(("127.0.0.1", port), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="dashboard", daemon=True).start()
    return server
