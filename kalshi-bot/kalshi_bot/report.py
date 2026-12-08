"""Performance report from the ledger."""
from __future__ import annotations

import csv
import io

from .ledger import Ledger


def build_report(ledger: Ledger, starting_cents: int | None = None) -> str:
    trades = ledger.all_trades()
    settled = [t for t in trades if t["settled"]]
    open_ = [t for t in trades if not t["settled"]]
    cost = lambda t: t["count"] * t["price_cents"] + t["fee_cents"]  # noqa: E731
    staked = sum(cost(t) for t in settled)
    pnl = sum(t["payout_cents"] - cost(t) for t in settled)
    wins = sum(1 for t in settled if t["payout_cents"] > 0)
    fees = sum(t["fee_cents"] for t in trades)
    exp_pnl = sum(t["count"] * 100 * t["model_prob"] - cost(t) for t in settled if t["model_prob"] is not None)
    lines = [
        "=== Kalshi bot report ===",
        f"last tick:          {ledger.get('last_tick', 'never')}",
        f"fills:              {len(trades)}  (settled {len(settled)}, open {len(open_)})",
        f"open exposure:      ${sum(cost(t) for t in open_) / 100:,.2f}",
        f"settled staked:     ${staked / 100:,.2f}",
        f"realized P&L:       ${pnl / 100:+,.2f}" + (f"  (ROI {pnl / staked:+.1%})" if staked else ""),
        f"model-expected P&L: ${exp_pnl / 100:+,.2f}  (what the model predicted for the same bets)",
        f"win rate:           {wins}/{len(settled)}" + (f"  ({wins / len(settled):.0%})" if settled else ""),
        f"fees paid:          ${fees / 100:,.2f}",
    ]
    curve = ledger.equity_curve()
    if curve:
        last = curve[-1]
        equity = last["cash_cents"] + last["exposure_cents"]
        lines.append(f"equity (cash+cost): ${equity / 100:,.2f}"
                     + (f"  (start ${starting_cents / 100:,.2f})" if starting_cents else ""))
    if trades:
        lines.append("")
        lines.append("recent fills:")
        for t in trades[-15:]:
            status = "open" if not t["settled"] else f"{t['result'].upper():>3} {(t['payout_cents'] - cost(t)) / 100:+7.2f}"
            lines.append(f"  {t['ts'][:16]}  {t['side'].upper():>3} x{t['count']:<3} @{t['price_cents']:>2}c  "
                         f"{status:<12} {t['label'] or t['ticker']}")
    return "\n".join(lines)


def trades_csv(ledger: Ledger) -> str:
    buf = io.StringIO()
    rows = ledger.all_trades()
    if rows:
        w = csv.writer(buf)
        w.writerow(rows[0].keys())
        w.writerows([tuple(r) for r in rows])
    return buf.getvalue()
