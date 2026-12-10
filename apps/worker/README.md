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

### Switching an existing database to the scalper profile

```powershell
pnpm db:scalper   # activates smc_scalper_v1, 0.50% risk, 7 trades/day, 3 positions,
                  # 2% daily / 5% weekly loss limits, DEMO auto-execute (never on LIVE)
```

### Replay backtest on real MT5 history

```powershell
cd apps\worker
.\.venv\Scripts\python -m backtest.smc_replay --mt5 --symbols XAUUSDc,XAGUSDc,BTCUSDc --days 30
```

Prints trades/day, win rate, total R, max consecutive losses, max drawdown (R) and
per-symbol / per-grade breakdowns. Run it before trusting the strategy with real money.
