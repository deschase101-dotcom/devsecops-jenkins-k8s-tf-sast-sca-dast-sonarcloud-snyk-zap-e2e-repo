"""CLI: python -m kalshi_bot {check,scan,once,run,report}"""
from __future__ import annotations

import argparse
import logging
import sys

from .bot import Bot, make_client
from .config import Config
from .ledger import Ledger
from .market import cents
from .report import build_report, trades_csv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kalshi_bot", description="Kalshi value-betting bot")
    ap.add_argument("command", choices=["check", "scan", "once", "run", "report"],
                    help="check: test connectivity/auth | scan: show opportunities, no orders | "
                         "once: one trading tick | run: loop 24/7 | report: performance")
    ap.add_argument("--csv", help="report: also write all fills to this CSV file")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cfg = Config.from_env()

    if args.command == "report":
        ledger = Ledger(cfg.db_path)
        print(build_report(ledger, cfg.paper_bankroll_cents if cfg.mode == "paper" else None))
        if args.csv:
            with open(args.csv, "w", newline="") as fh:
                fh.write(trades_csv(ledger))
            print(f"\nwrote {args.csv}")
        return 0

    if args.command == "check":
        client = make_client(cfg)
        print(f"env={cfg.env} mode={cfg.mode} base={cfg.base_url}")
        print("exchange status:", client.exchange_status())
        if client.authenticated:
            print(f"balance: ${(cents(client.get_balance(), 'balance') or 0) / 100:,.2f}")
        else:
            print("no API key configured: public market data only (fine for paper mode)")
        for sport, series in cfg.series:
            n = sum(1 for _ in client.iter_markets(series_ticker=series, status="open", max_pages=5))
            print(f"  {series:<20} {sport:<10} {n} open markets")
        return 0

    bot = Bot(cfg)
    if args.command == "scan":
        print(bot.tick(trade=False))
    elif args.command == "once":
        print(bot.tick(trade=True))
    else:
        bot.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
