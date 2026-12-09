# Kalshi bot

A bot that trades Kalshi sports game markets using the repo's own **ProScore** model
(`prediction-site/`) as its signal. It runs 24/7, keeps a full ledger, and reports
how it is doing.

> **Read this first.** Kalshi is a real-money exchange. Fees (up to ~1.75¢ per contract
> at 50¢) and bad fills eat small edges, and a model that looks good in a backtest can
> still lose live. The bot starts in **paper mode** on purpose. Let it paper-trade for a few
> weeks. Only go live with money you can afford to lose, and only if
> `report` shows realized P&L tracking the model's expected P&L.

## How it works

Every `POLL_SECONDS` (default 5 min) the bot does this:

1. **Settles** markets it holds that have resolved, and books the payouts.
2. **Loads** `predictions.json`. The repo workflow refreshes it about every 2 hours. The bot
   won't trade if the file is more than 36 h old.
3. **Lists** every open event in the configured Kalshi series: EPL, UCL, La Liga, Serie A,
   Bundesliga, Ligue 1 (home / tie / away), and NBA and NHL (winner).
4. **Matches** each event to a ProScore game by team names and date. Ambiguous matches are skipped.
5. Computes `edge = model probability − (ask + fee)` for buying YES and for buying NO in every
   market, and keeps the best side per event if it clears `MIN_EDGE` (6¢).
6. **Checks** the price and depth against the live order book, then sizes the bet with
   fractional Kelly (15 %).
7. Passes every order through **hard risk limits**, then sends an *immediate-or-cancel* limit
   order at the ask. Nothing is left resting on the book.

Safety rules:
- It never trades a game that has started or starts within 30 min. The model is pre-match.
- It trades each event at most once, and never stacks or re-enters.
- Default limits: $5 per order, $10 per event, $50 total exposure, 15 open events, and a
  $25 daily loss limit. Trading halts if cash falls below $5.
- **Kill switch:** `touch data/STOP` blocks new orders at once. Delete the file to resume.
- Live trading needs `BOT_MODE=live` **and** `BOT_CONFIRM_LIVE=yes`.

## Modes

| `KALSHI_ENV` | `BOT_MODE` | What happens |
|---|---|---|
| `prod` | `paper` | **Recommended start.** Real prices and order books, simulated fills, no API key needed |
| `demo` | `live` | Real orders on Kalshi's sandbox with fake money (needs a demo API key). Use it to test the order path |
| `prod` | `live` | Real money |

Paper mode fills against the real order book: it walks the asks up to your limit price and
charges the real fee formula. That is about as close to live as a simulation gets. It still
assumes your order would not have moved the market.

Note: the demo exchange has its own markets and thin liquidity. For a meaningful paper test
use `KALSHI_ENV=prod BOT_MODE=paper`.

## Windows laptop: no terminal needed

1. Install Python from python.org and tick **"Add python.exe to PATH"**.
2. Download the ZIP of this branch and extract it to a short folder such as `C:\kb`.
   Longer paths hit Windows' path-length limit.
3. Open the `kalshi-bot` folder and double-click **`setup-windows.bat`**.

Setup creates two desktop icons and starts the bot automatically when you log in:

- **Kalshi Bot** starts the bot in the background, with no window, and opens the dashboard
  at http://127.0.0.1:8765. You can close the browser tab; the bot keeps running.
- **Stop Kalshi Bot** stops it.

The dashboard shows cash, open and settled bets, profit/loss against what the model
expected, and the activity log. It refreshes every minute. The bot pauses while the laptop
sleeps and carries on when it wakes.

## Quick start (local)

```bash
cd kalshi-bot
pip install -r requirements.txt
cp .env.example .env        # then set KALSHI_ENV=prod, BOT_MODE=paper
python -m kalshi_bot check  # connectivity + which series have open markets
python -m kalshi_bot scan   # show what it would buy right now, no orders
python -m kalshi_bot run    # loop forever (Ctrl-C to stop)
python -m kalshi_bot report --csv fills.csv
```

## Run it 24/7

**Docker Compose** works on any VPS, a home server or a Raspberry Pi:

```bash
cd kalshi-bot
cp .env.example .env && nano .env
docker compose up -d --build
docker compose logs -f
docker compose exec kalshi-bot python -m kalshi_bot report
```

`restart: unless-stopped` brings it back after crashes and reboots. The ledger is kept in `./data`.

**Kubernetes:** see `deploy/k8s/kalshi-bot.yaml`. It sets up one replica with the `Recreate`
strategy so two copies never trade at once, a PVC for the ledger, the key as a Secret, and a
non-root, read-only filesystem.

## Going live

1. On kalshi.com go to **Account → API keys**, create a key, and save the `.pem` as
   `kalshi-bot/kalshi.pem`. It is git-ignored, so don't commit it anywhere.
2. Optional: test the order path on demo first. Use a separate demo key from demo.kalshi.co,
   with `KALSHI_ENV=demo BOT_MODE=live BOT_CONFIRM_LIVE=yes`.
3. Set `KALSHI_ENV=prod BOT_MODE=live BOT_CONFIRM_LIVE=yes` and `KALSHI_API_KEY_ID=...`.
   Keep the limits small.
4. Live and paper keep separate ledgers (`data/ledger-<mode>-<env>.sqlite`), so the results
   never mix.

## Checking the results

`python -m kalshi_bot report` shows:

- **Realized P&L and ROI** on settled bets.
- **Model-expected P&L** for the same bets. This is the key number. If realized P&L keeps
  falling well below it over 100+ bets, the model is overconfident against Kalshi's prices.
  Stop and recalibrate before risking money.
- Win rate, fees paid, open exposure, and the latest fills.

## Configuration

Every setting is an environment variable. See `.env.example` for the full list with comments.
`KALSHI_SERIES` takes `sport:SERIES_TICKER` pairs. If Kalshi renames a series,
`python -m kalshi_bot check` shows `0 open markets` for it. Find the new ticker on the
market's Kalshi page and update the variable.

## Tests

```bash
python -m pytest -q
```

The tests cover request signing (verified with the public key), fee maths, both order-book
formats (cents and `_dollars`), team-name matching, kickoff parsing, risk limits, the kill
switch, and full paper-trading runs (buy → hold → settle) against a fake exchange.

## Code map

```
kalshi_bot/client.py       Kalshi REST client: RSA-PSS auth, throttling, retries
kalshi_bot/market.py       order book / price parsing (cents and _dollars fields), fee formula
kalshi_bot/predictions.py  load ProScore predictions, kickoff times, team-name matching
kalshi_bot/strategy.py     value strategy: edge, order-book confirmation, Kelly sizing
kalshi_bot/risk.py         hard limits, daily loss limit, kill switch
kalshi_bot/broker.py       PaperBroker (simulated against the live book) and LiveBroker
kalshi_bot/ledger.py       SQLite record of fills, settlements and equity
kalshi_bot/bot.py          the 24/7 loop
kalshi_bot/report.py       performance report
```
