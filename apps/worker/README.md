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

## SMC Scalper — Gold · Silver · Bitcoin (`smc_scalper_v1`)

Multi-timeframe Smart Money Concepts scalper, scanned on every closed **M3** candle
for every symbol in `MT5_SYMBOL` + `MT5_SYMBOLS`:

| Step | Timeframe | Rule |
|------|-----------|------|
| Bias | M15 | close > EMA50 > EMA200 and EMA50 rising (BUY), mirror for SELL; no bias → no trade |
| Setup | M5 | last 6 bars pull back into a **fresh** Order Block / FVG, inside discount (BUY) / premium (SELL) |
| Entry | M3 | last closed candle is the first to close beyond the latest M3 swing (CHoCH) → MARKET order |
| Risk | — | SL beyond the M3 pullback extreme + 0.3×ATR(M3) (+spread for SELL); TP = 2R; skip if spread > 25% of risk or no room to opposing M5 liquidity |
| Quality | — | confluence score (OB/FVG, liquidity sweep, displacement, volume, RSI, London/NY overlap) → grade A+/A/B; score < 4 → skip |

Per-instrument profiles (`app/market/instruments.py`):

| Asset | Sessions (UTC) | Weekend / rollover | Max spread | Correlation group |
|-------|----------------|--------------------|------------|-------------------|
| Gold `XAU*` | London + New York | closed / blocked | `maxSpread` setting | METALS |
| Silver `XAG*` | London + New York | closed / blocked | 0.060 | METALS |
| Bitcoin `BTC*` | 24h | open / not blocked | 35.00 | CRYPTO |

Exposure guards: max 1 position per symbol, `maxPositions` total (≤ 3), `maxDailyTrades`
total, `MAX_TRADES_PER_SYMBOL_PER_DAY` per symbol, `SYMBOL_COOLDOWN_MINUTES` after a trade,
and no same-direction Gold + Silver stacking.

## ICT strategies (all M15/M5 analysis, M3 entry, all symbols)

Built on `app/strategy/mtf_base.py` (shared filters, M15 bias, SL/TP, grading) and
registered in `app/strategy/registry.py`. Scanner priority per symbol & M3 candle:
`smc_scalper_v1` → `cisd_v1` → `turtle_soup_v1` → `crt_v1` (first proposal wins).
None of them trades against a clear M15 trend; an aligned trend adds +2 confluence.

| Strategy | Setup | Entry trigger (M3) | Stop / target |
|----------|-------|--------------------|---------------|
| `cisd_v1` — Change in State of Delivery | A run of ≥2 same-direction candles (delivery leg) sweeps liquidity (M3 range extreme or M5 sweep) | First close beyond the **open** of the leg's first candle | Beyond leg extreme / 2R |
| `turtle_soup_v1` — ICT Turtle Soup | Previous-day high/low, Asian-session high/low, or M15 swing level is broken by ≤ 1×ATR(M5) | First close back inside the level (failed breakout) | Beyond sweep extreme / 2R; one trade per level per day |
| `crt_v1` — Candle Range Theory | Last closed M15 candle = range; next M15 period sweeps one side (≤ 50% of range) without touching the other | First close back inside the range | Beyond sweep extreme / **opposite range extreme**, only if ≥ 2R |

Backtest any combination: `--strategies cisd_v1,crt_v1` or `--strategies all`.

### 90-day replay results (Exness Standard, Gold/Silver 89 days, BTC 69 days)

| Set (2R target) | Trades/day | Win rate | Total | Max losing streak | Max DD |
|-----------------|-----------:|---------:|------:|------------------:|-------:|
| `cisd_v1` only | 1.92 | 36.0% | **+10.0R** | 8 | 13.0R |
| `smc_scalper_v1` only | 0.68 | 34.1% | +1.0R | 8 | 9.0R |
| `smc_scalper_v1` + `cisd_v1` (**active by default**) | 2.38 | 33.5% | +1.0R | 8 | 20.0R |
| all four | 6.06 | 31.7% | +17.3R | 12 | 31.7R |

Lower targets raise the win rate but lose money after spread (all four at 1R:
36.8% / −39.4R; at 0.5R: 43.8% / −39.8R). Turtle Soup and CRT were negative on
their own in every 90-day run. In the CISD-only run, BTC lost −6R while Silver made
+14R. A small sample: validate on DEMO before trusting any of these numbers.

### Switching an existing database to the scalper profile

```powershell
pnpm db:scalper   # seeds all 4 strategies, activates cisd_v1 + smc_scalper_v1, 0.50% risk, 7 trades/day, 3 positions,
                  # 2% daily / 5% weekly loss limits, DEMO auto-execute (never on LIVE)
```

### Replay backtest on real MT5 history

```powershell
cd apps\worker
.\.venv\Scripts\python -m backtest.smc_replay --mt5 --symbols XAUUSDc,XAGUSDc,BTCUSDc --days 30
```

Prints trades/day, win rate, total R, max consecutive losses, max drawdown (R) and
per-symbol / per-grade breakdowns. Run it before trusting the strategy with real money.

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
