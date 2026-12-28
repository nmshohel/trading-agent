# Python Trading Worker (`apps/worker`)

Windows-hosted MT5 connector, market data normalizer, deterministic strategy/risk engine, AI explanation client, and backtesting module.

## Setup (Windows, Python 3.11 / 3.12 recommended for `MetaTrader5`)

```powershell
cd apps\worker
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest
```

Never commit `.env` or MT5 passwords. Store broker credentials in Windows Credential Manager.

## Strategy: `Ema-20-Low-High` (Gold M15, Bitcoin M5)

The only strategy (`app/strategy/ema_20_low_high.py`, registered in
`app/strategy/registry.py`). The worker scans on every M3 and M5 candle close and acts on the
candle that just closed:

| Step | Timeframe | Rule |
|------|-----------|------|
| Instruments / time | — | no filter of its own: the Settings page's Instruments & Sessions decide which instruments trade and when |
| Trend | M15 | BUY needs close > EMA50 > EMA200 with EMA50 rising; mirror for SELL |
| Sideways filter | M15 | optional `m15AdxMin`: no entry while ADX(14) is below it (0 = off) |
| Entry | Gold M15, others M5 | BUY on the first close above EMA20(high), SELL on the first close below EMA20(low) |
| Exit | same as the entry | BUY closes on a close below EMA20(low), SELL on one above EMA20(high) (`app/jobs/indicator_exit.py`) |
| Risk | — | protective SL beyond the opposite band (1 ATR buffer, at least 1.5 ATR); TP parked at 10R |

With Gold still on M5 bands: 100-day Gold replay (Sep–Dec 2026, band exit simulated): 66 trades, 30.3% win, +11.29R,
max DD 7.24R; with `m15AdxMin` 15: 53 trades, +12.22R, max DD 6.3R. Nov–Dec was negative
either way. Validate on DEMO before trusting these numbers.

Per-instrument profiles (`app/market/instruments.py`) give each asset its default
sessions, spread cap and correlation group. The owner can switch Gold / Silver / Bitcoin
on or off and pick their sessions on the Settings page (`sessionWindows.instruments`).

| Asset | Default sessions (UTC) | Weekend / rollover | Max spread | Correlation group |
|-------|------------------------|--------------------|------------|-------------------|
| Gold `XAU*` | London + New York | closed / blocked | `maxSpread` setting | METALS |
| Silver `XAG*` | London + New York | closed / blocked | 0.060 | METALS |
| Bitcoin `BTC*` | 24h | open / not blocked | 35.00 | CRYPTO |

Exposure guards: max 1 position per symbol, `maxPositions` total (≤ 3), `maxDailyTrades`
total, `MAX_TRADES_PER_SYMBOL_PER_DAY` per symbol, `SYMBOL_COOLDOWN_MINUTES` after a trade,
and no same-direction Gold + Silver stacking.

### Applying the profile to an existing database

```powershell
pnpm db:scalper   # upserts Ema-20-Low-High (active), 0.50% risk, 10 trades/day, 3 positions,
                  # 10% daily / 20% weekly loss limits, DEMO auto-execute (never on LIVE)
```

### Replay backtest on real MT5 history

```powershell
cd apps\worker
.\.venv\Scripts\python -m backtest.smc_replay --mt5 --symbols XAUUSDm --days 30
```

Prints trades/day, win rate, total R, max consecutive losses, max drawdown (R) and
per-symbol breakdowns. Run it before trusting the strategy with real money.

## Telegram alerts (optional)

The worker can send a Telegram message for:

- each new signal or proposal (symbol, direction, entry, SL, TP, lots, RR, grade)
- each order fill or rejection
- each closed bot position, whether by TP, SL or a manual close, with the net P/L
- the kill switch or pause turning on or off
- MT5 and worker-loop errors (each error at most once per 10 minutes)

To set it up:

1. In Telegram, message **@BotFather**, send `/newbot` and copy the bot token.
2. Send any message to your new bot. Then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `result[0].message.chat.id`.
3. Add both values to `apps/worker/.env`. This file is never committed.
   ```
   TELEGRAM_BOT_TOKEN=123456:ABC...
   TELEGRAM_CHAT_ID=123456789
   ```
4. Restart the worker. It sends "Trading worker started" when the alerts are working.

Messages are sent on a background thread. If Telegram fails, the worker logs a warning and keeps trading. The token is never written to the logs.
