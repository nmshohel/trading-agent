# Ema-Smart-Strategy (EMA 20 Smart Pullback)

## Technical Requirements & Implementation Specification

**Project:** Existing AI Trading Agent --- New Strategy Module\
**Strategy name (Settings, Telegram, reports):** `Ema-Smart-Strategy`\
**Strategy version:** `1.0.0`\
**Platform:** MetaTrader 5\
**Strategy, risk and execution:** existing Python worker (`apps/worker`)\
**API / dashboard:** existing Node.js + TypeScript API and Next.js web app\
**Database:** PostgreSQL (Prisma)\
**Markets:** Gold (`XAUUSDm`) and Bitcoin (`BTCUSDm`)\
**Signal timeframe:** M5\
**Last updated:** 28 December 2026

------------------------------------------------------------------------

## 0. Owner decisions

These decisions take precedence over anything else in this document.

1.  **The existing strategy stays as it is.** `Ema-20-Low-High` keeps its
    rules (Gold M15, Bitcoin M5), parameters and exits.
2.  **The new strategy is a separate one**, `Ema-Smart-Strategy`, with its
    own ON/OFF switch in Settings, next to the existing strategy's. It is
    created switched OFF.
3.  **Both may run at the same time**, so their results can be compared.
4.  **The new strategy has priority.** When both have a signal on the same
    symbol in the same scan, only `Ema-Smart-Strategy` trades, even when
    the directions differ (see 13.3).
5.  **Python worker, not TypeScript.** The strategy, risk and order code
    already live there. No HTTP bridge is built.
6.  **Backtest first.** No demo order is sent before the backtest report
    (section 19) has been reviewed by the owner.
7.  **One open position per symbol**, shared by both strategies.
8.  **Risk per trade is 0.25%** for the new strategy only, both when the
    proposal is made and when the order is sent (13.4). The existing strategy
    keeps using the risk in Trading Settings.
9.  **Gold is not held over the weekend.** An open Gold trade of this
    strategy is closed on Friday, 30 minutes before the market closes (12).

### Initial parameters

All values are starting hypotheses, set per instrument in the strategy's
parameters, and are to be checked in the backtest. "Candles" are completed
candles.

  Parameter                              Gold          Bitcoin
  -------------------------------------- ------------- -------------
  Trend EMAs on H4 and H1                50 / 200      50 / 200
  EMA 50 slope lookback                  6 candles     6 candles
  Channel period (M15 and M5)            20            20
  Pullback maximum age                   8 M15         8 M15
  Swing left / right (M15 and M5)        3 / 3         3 / 3
  Swept swing maximum age                48 M15        48 M15
  Sweep distance (x ATR M15)             0.05--1.0     0.05--1.0
  Setup expiry after the sweep           12 M5         12 M5
  ADX(14) minimum, M15                   22            22
  ATR(14), M15: ratio to 96-bar median   0.5--3.0      0.5--3.0
  Stop buffer (x ATR M15)                0.2           0.2
  Maximum stop distance (x ATR M15)      2.5           2.5
  Take-profit                            2.0R          2.0R
  Minimum reward/risk at execution       1.8           1.8
  Friday close before market close       30 minutes    not used
  Maximum spread                         Trading       35.00
                                         Settings
  Maximum spread / stop distance         25%           25%
  Risk per trade                         0.25%         0.25%
  Maximum trades per day                 3             3

------------------------------------------------------------------------

## 1. Purpose

Implement a new, independently configurable strategy,
`Ema-Smart-Strategy`, in the existing AI trading agent. Do not replace or break the current strategy. The new
strategy must be selectable, testable, and deployable independently.

The strategy uses:

-   EMA 20 High/Low channel: M15 for the pullback, M5 for the entry
    confirmation
-   H4 and H1 trend alignment
-   M15 liquidity-sweep detection
-   M5 market-structure confirmation (BOS/CHoCH)
-   ADX and ATR filters
-   Risk-based position sizing
-   Strict execution safeguards and trade journaling

**Important:** This is a hypothesis to validate, not a proven profitable
system. No win-rate or profitability guarantee is implied. Keep live
execution disabled until historical, out-of-sample, and demo forward
tests pass the acceptance criteria.

## 2. Scope and non-goals

### In scope

1.  Add the strategy as a new strategy module in the existing codebase.
2.  Reuse the worker's existing MT5, risk, order, Telegram and API code,
    and the existing PostgreSQL tables.
3.  Support Gold and BTC with separate symbol-specific configuration.
4.  Generate auditable BUY, SELL, and NO_TRADE decisions.
5.  Store signals, decisions, execution outcomes, and performance
    metrics.
6.  Show results per strategy, so the two strategies can be compared.
7.  Support backtest, demo, and live modes with explicit mode
    separation.

### Out of scope for the first release

-   Machine-learning prediction or autonomous parameter mutation
-   Martingale, grid, averaging down, or recovery trading
-   Copy trading or multi-account allocation
-   Automatic optimization directly on live funds
-   Trailing stop, break-even, partial close, or any time-based exit other
    than the Friday close of Gold
-   Any change to the rules of `Ema-20-Low-High`
-   Assuming broker symbol names, contract sizes, tick values, or
    trading sessions

## 3. Strategy overview

### Timeframes

  Timeframe   Purpose
  ----------- -------------------------------------
  H4          Major trend direction
  H1          Trend confirmation
  M15         Pullback, liquidity sweep, ADX, ATR
  M5          Structure break and entry confirmation

All calculations must use completed candles only. The currently forming
candle must never trigger a signal or be used in a backtest decision.

### Indicators

  Indicator        Parameters                   Use
  ---------------- ---------------------------- ------------------------------
  EMA High         Period 20, applied to High   Upper channel
  EMA Low          Period 20, applied to Low    Lower channel
  EMA trend fast   Period 50, Close             H4/H1 trend
  EMA trend slow   Period 200, Close            H4/H1 trend
  ADX              Period 14, M15               Trend-strength filter
  ATR              Period 14, M15               Volatility and stop distance

Indicator implementation must be validated against MT5 indicator values
or a trusted reference implementation. Reuse `app/market/indicators.py`.

Warm-up: at least 400 completed candles on H4, H1 and M15, and 300 on M5;
fewer means `NO_TRADE` (`INSUFFICIENT_HISTORY`). H4 is not supported by the
worker yet and must be added to its timeframes. A higher-timeframe candle
may be used only from its close time onwards.

## 4. Market and symbol configuration

Reuse the existing configuration; do not add a second one.

-   **Symbols:** the worker's `MT5_SYMBOL` / `MT5_SYMBOLS`. Gold and Bitcoin
    are recognised by the existing instrument profiles.
-   **Where and when to trade:** the Settings page's "Instruments &
    Sessions". It applies to both strategies.
-   **News:** the existing blackout windows block new entries.
-   **Gold:** no entries on weekends or in the rollover (21:00--22:00 UTC),
    as today.
-   **Spread:** see the parameter table in section 0.
-   Existing session hours are fixed UTC hours. Daylight-saving shifts are
    not handled today and are not part of this work.
-   Read tick size, tick value, contract size, volume
    minimum/maximum/step, stop level, freeze level, filling modes, and
    trading permissions from the broker. Never assume these values.

## 5. Trend detection

### H4 and H1 bullish conditions

A timeframe is bullish when all configured conditions pass:

1.  EMA 50 \> EMA 200.
2.  EMA 50 slope over the 6-candle lookback is positive.
3.  Latest completed close is above EMA 50.

### H4 and H1 bearish conditions

1.  EMA 50 \< EMA 200.
2.  EMA 50 slope over the 6-candle lookback is negative.
3.  Latest completed close is below EMA 50.

### Alignment

-   BUY candidates require both H4 and H1 bullish.
-   SELL candidates require both H4 and H1 bearish.
-   If timeframes disagree, are flat, or data is stale/incomplete:
    `NO_TRADE`.

Both timeframes must be aligned when the sweep candle closes and stay aligned
on every M5 close until the entry. If either is lost, the setup ends
(`TREND_LOST`) and does not come back when the trend returns.

Slope = EMA 50 now minus EMA 50 six completed candles earlier. The first
version has no minimum separation or slope size; thresholds may be tested
later. Avoid arbitrary assumptions that a single EMA
crossover guarantees a trend.

## 6. EMA 20 High/Low pullback

Calculate on M15 and, separately, on M5:

-   `upperBand = EMA(High, 20)`
-   `lowerBand = EMA(Low, 20)`

The channel is context, not a standalone signal.

### Pullback (M15)

-   BUY: a completed M15 candle has `low <= upperBand`.
-   SELL: a completed M15 candle has `high >= lowerBand`.
-   The pullback candle is the sweep candle itself or one of the 8 M15
    candles before it.

This is a loose condition: most sweeps will meet it. The backtest must
report how many setups it rejects; if almost none, it can be dropped or
tightened.

### Entry confirmation (M5)

-   BUY: a completed M5 candle closes above the M5 `upperBand`.
-   SELL: a completed M5 candle closes below the M5 `lowerBand`.

## 7. Liquidity-sweep detection

Use confirmed swing points, initially with configurable `left = 3` and
`right = 3` candles.

A swing is confirmed only after the required right-side candles have
closed. Never use future candles to confirm a swing in historical
simulation.

### Bullish sweep

-   Identify a previously confirmed M15 swing low.
-   A later completed candle trades below that swing low.
-   The same candle closes back above the swing-low level.
-   Record the swing level, sweep candle time, penetration distance, and
    close-back distance.

### Bearish sweep

-   Identify a previously confirmed M15 swing high.
-   A later completed candle trades above that swing high.
-   The same candle closes back below the swing-high level.
-   Record the swing level, sweep candle time, penetration distance, and
    close-back distance.

Constraints (values in section 0):

-   A swing low is the lowest low of itself, the 3 candles before it and
    the 3 after it (mirror for a swing high). It is known only once the
    third candle after it has closed.
-   Only the most recent confirmed swing that no later candle has traded
    beyond can be swept. The first candle to trade beyond it either forms
    the sweep or uses the swing up.
-   The sweep is made by one candle; multi-candle sweeps are not used.
-   Penetration beyond the swing level must be 0.05--1.0 x ATR(14, M15).
-   A swing older than 48 M15 candles is ignored.
-   Equal-high/equal-low liquidity pools are a possible later enhancement.

A sweep alone is not an entry signal. It must be followed by the
required M5 structure and EMA confirmation.

## 8. Market-structure confirmation

Detect confirmed M5 swing highs and lows (3 / 3) using the same
no-lookahead rules.

### Structure state (M5)

From the last two confirmed swing highs and the last two confirmed swing
lows:

-   **Bullish:** higher high and higher low.
-   **Bearish:** lower high and lower low.
-   **Neutral:** anything else.

### Structure break

-   BUY: after the sweep candle has closed, a completed M5 candle closes
    above the most recent confirmed M5 swing high.
-   SELL: after the sweep candle has closed, a completed M5 candle closes
    below the most recent confirmed M5 swing low.
-   The swing must be confirmed before the breaking candle closes, and no
    earlier candle may have closed beyond it. Each level is used once.

The state just before the break names it:

  State before the break       BUY break   SELL break
  ---------------------------- ----------- ------------
  Bullish                      BOS         CHoCH
  Bearish                      CHoCH       BOS
  Neutral                      CHoCH       CHoCH

Both types are accepted. Record the type, broken level, confirmation
candle, and event sequence, so their results can be compared.

### Order of events

`trend aligned -> pullback -> M15 sweep -> M5 structure break -> M5 EMA close -> risk validation -> order`

-   The pullback and the sweep may be the same M15 candle.
-   The structure break and the EMA close may be the same M5 candle.
-   The EMA close may not come before the structure break.
-   The entry signal is the first M5 candle on which every condition is
    true.

### A setup ends without a trade when

-   12 M5 candles have closed since the sweep candle closed (`EXPIRED`).
-   An M5 candle closes beyond the sweep extreme (`SWEEP_INVALIDATED`).
-   H4 or H1 is no longer aligned (`TREND_LOST`).
-   A newer valid sweep in the same direction replaces it (`REPLACED`).

## 9. ADX and volatility filters

Both are read on the latest completed M15 candle at the entry signal.

-   ADX(14) below 22: reject (`ADX_TOO_LOW`). There is no "wait" zone; the
    setup may still trigger on a later M5 candle before it expires.
-   ATR(14) divided by its median over the last 96 M15 candles must be
    between 0.5 and 3.0 (`VOLATILITY_OUT_OF_RANGE`).

ADX indicates strength, not direction. Direction comes from the trend
and structure rules.

Test ADX minimums of 18, 22 and 25 separately for Gold and BTC on the
development data only.

Also reject a trade when ATR is unavailable, market data is stale, or the
spread is above its limits.

## 10. Entry rules

A BUY is eligible only when all mandatory conditions are true:

1.  H4 bullish.
2.  H1 bullish.
3.  Valid M15 pullback into/through the EMA 20 channel.
4.  Valid, recent M15 bullish liquidity sweep.
5.  M5 bullish BOS or CHoCH confirmed after the sweep.
6.  Completed M5 candle closes above the M5 EMA 20 High.
7.  ADX filter passes.
8.  Spread and execution filters pass.
9.  Valid stop and target can be calculated.
10. Reward/risk at the live price is at least 1.8.
11. Risk guard approves the trade.
12. No conflicting or duplicate position/setup exists.

SELL is the exact directional inverse.

If any mandatory condition fails, return `NO_TRADE` with
machine-readable reason codes. The order is a market order sent when the
signal candle closes. A signal more than 240 seconds old is not traded.

## 11. Scoring model (recorded only)

In version 1.0.0 the score **never blocks or allows a trade**. Every trade
has already met the mandatory conditions, so the score is stored to learn
later whether higher scores really do better.

  Component              Points   Full points when
  -------------------- -------- ----------------------------------------
  H4 trend alignment         15   always (mandatory)
  H1 trend alignment         15   always (mandatory)
  EMA pullback quality       15   candle also reaches the far band
  Liquidity sweep            15   closes in the outer third of its range,
                                  away from the sweep
  BOS/CHoCH                  15   break candle body >= 50% of its range
  ADX                        10   ADX >= 25
  Candle confirmation         5   entry candle body >= 50% of its range
  Spread                      5   spread <= 10% of the stop distance
  Session/volatility          5   ATR ratio 0.8--2.0
  **Total**             **100**

A component that misses its condition gets half its points. Do not interpret
a score as a probability of winning. A score threshold may be introduced
only in a later version, after validation data supports it.

## 12. Stop-loss and take-profit

### Stop-loss

-   BUY: sweep low minus 0.2 x ATR(14, M15).
-   SELL: sweep high plus 0.2 x ATR(14, M15) plus the current spread (a SELL
    is closed at the ask price).
-   If the stop is more than 2.5 x ATR(14, M15) from entry, or closer than
    the broker allows, reject the setup; do not move the stop.
-   Reject when the spread is more than 25% of the stop distance.

### Take-profit

-   Fixed at 2.0R from the planned entry. It is not moved.
-   At execution the reward/risk, measured from the live price, must be at
    least 1.8. This replaces the account's minimum (currently 2.0) for this
    strategy only.
-   Record whether an opposing confirmed M15 or H1 swing lies closer than
    the target. It does not block the trade in version 1.0.0.

### Exit

The position closes at its SL or TP, by hand, through an existing safety
function, or at the Friday close below. The EMA-band exit of
`Ema-20-Low-High` must never touch it.

**Friday close (Gold only).** Close any open Gold position of this strategy
30 minutes before the Friday market close, and open no new one after that
time. A price gap on Monday could otherwise jump past the stop and lose more
than 1R. MT5's Python API does not give the broker's trading hours, so use the
worker's existing Friday cutoff of 21:00 UTC: close at 20:30 UTC (02:30
Saturday, Bangladesh time). Early closes on holidays are not detected; the
owner closes such trades by hand. If the close fails, retry and send a Telegram alert. Record the exit reason as `WEEKEND_CLOSE`.
The backtest applies the same rule. Bitcoin positions, and Gold positions of
`Ema-20-Low-High`, are not affected.

Store planned RR and actual realized R separately. After execution,
recalculate the actual risk using the fill price and volume. If it exceeds
0.375% of equity (1.5 x the planned risk), close the position at once and
send a Telegram alert.

## 13. Risk management

### 13.1 Limits of the new strategy

  Rule                          Value
  ----------------------------- ------------------------------------------
  Risk per trade                0.25% of equity
  Daily loss                    1% of the day's starting equity
  Weekly loss                   4% of the week's starting equity
  Trades per day                3 per symbol
  Consecutive losses            3 on a symbol: stop there until next day
  Reward/risk                   2.0 planned, at least 1.8 at execution

-   Loss limits count this strategy's own realized and floating P/L.
    Reaching one stops new entries of this strategy only.
-   The daily limit is 1% because 3 trades on each of 2 instruments can lose
    about 1.5% at most; a 2% limit would never be reached.
-   Days start at 00:00 UTC (06:00 Bangladesh time); weeks on Monday.
-   Risk is never raised after a loss. It is already at the 0.25% minimum,
    so it is not reduced further.

### 13.2 Account limits

The existing Trading Settings (daily and weekly loss, maximum positions,
maximum daily trades), the kill switch and pause stay in force for both
strategies together. On 28 December 2026 they were: risk 2% (existing
strategy), daily loss 10%, weekly loss 20%, 2 positions, 10 trades a day.
These are far looser than 13.1; the owner should review them before any live
trading.

### 13.3 Running next to the existing strategy

  Situation on a symbol                       Result
  ------------------------------------------- ------------------------------
  Both signal in the same scan                Ema-Smart-Strategy trades
  Only one signals, no open position          That one trades
  Either strategy has an open position        No new trade by either
  An account limit is reached                 No new trade by either
  Both signal, but the new one fails risk     The existing one may trade
  checks

-   An open position is never closed or reversed to make room for the other
    strategy.
-   **Blocked signals must be recorded.** The existing strategy trades more
    often and will sometimes hold the position when the new one signals (and
    the other way round). Store every signal that met the strategy's rules but
    was not traded, with its entry, SL and TP and the reason: open position,
    maximum positions, daily trades, loss limit, priority, or failed
    execution check. Without this the comparison is unfair.
-   Blocked `Ema-Smart-Strategy` signals are later resolved against candle
    data to a hypothetical R. Report these apart from real trades.

### 13.4 Checks when the order is sent

The worker calculates the volume and checks the trade again just before it
sends the order. Today that step reads risk and minimum reward/risk from
Trading Settings (2% and 2.0), whatever the strategy. For this strategy it
must use the strategy's own values:

-   risk 0.25%. With the account setting the lot would be 8 times too large.
-   minimum reward/risk 1.8. The target is exactly 2.0R from the planned
    entry, so with a minimum of 2.0 the smallest adverse price move would
    cancel the order.

The volume may never exceed the volume in the proposal. If the strategy's own
values cannot be read, reject the order; never fall back to the account
values.

### Position sizing

Use broker-side profit calculation (MT5 `order_calc_profit`) for a
hypothetical one-lot trade from planned entry to stop.

``` text
riskAmount = accountEquity * 0.25 / 100
lossPerLot = abs(order_calc_profit(1 lot, entry, stop))
rawVolume = riskAmount / lossPerLot
```

Normalize volume down to the broker's permitted step. If minimum volume
would exceed the risk budget, reject the trade. Recalculate using actual
fill price before considering the trade fully protected.

### Mandatory guards

-   Daily and weekly loss limits include realized P/L and, for emergency
    protection, current floating P/L.
-   Track account-level and symbol-level exposure.
-   Check free margin and margin requirements.
-   Reject duplicate signal IDs and duplicate signal-candle entries.
-   Stop new entries if MT5 disconnects, account state is unknown, or
    market data is stale.
-   Never increase risk to recover a loss.
-   No martingale, grid, or averaging down.
-   Provide a manual global kill switch.
-   Existing positions must continue to be monitored even when new
    entries are disabled.

## 14. Strategy state machine

Use one state machine per symbol and setup:

``` ts
type SetupState =
  | "SCANNING"
  | "TREND_CONFIRMED"
  | "PULLBACK_DETECTED"
  | "LIQUIDITY_SWEPT"
  | "STRUCTURE_CONFIRMED"
  | "ENTRY_READY"
  | "SUBMITTED"
  | "BLOCKED"
  | "EXPIRED"
  | "INVALIDATED"
  | "REJECTED";
```

Order states after `SUBMITTED` (including `UNKNOWN`, partial fill and
rejection) are handled by the existing order tables, not by this machine.

Rules:

-   Setup transitions must be monotonic and causal.
-   Each transition carries its candle time and evidence.
-   One sweep or structure event can be consumed by only one setup.
-   The state is recalculated from completed candles on every scan, so a
    restart gives the same state. Final outcomes are stored in PostgreSQL.
-   A signal has a unique key built from strategy, symbol, direction and
    sweep candle time. The API already refuses a repeated key.

## 15. MT5 integration

No HTTP bridge is needed: the worker talks to MT5 directly and already
covers account checks, symbol specifications, order preflight, submission,
idempotency, locking, reconciliation, position sync and closing. Reuse it.

Requirements for the new strategy:

-   Use the same magic number as the existing strategy (`260101`). Position
    sync and limits rely on it; a different number would leave the new trades
    unrecognised. Tell strategies apart by the proposal's strategy, not by
    the magic number.
-   Create trades through the existing proposal flow. Demo auto-execute,
    manual approval, the AI check, Telegram alerts and proposal expiry work
    as they do for the existing strategy.
-   Persist the proposal before sending an order.
-   If a submission times out or its result is ambiguous, reconcile with the
    broker before any retry. Never send it twice.
-   Use a fresh broker tick and the existing maximum deviation at execution.
-   Handle partial fills, rejections, requotes, market closure and
    disconnects through the existing code; add tests where they are missing.

## 16. PostgreSQL data model requirements

  Needed record                 Where
  ----------------------------- ------------------------------------------
  Strategy, ON/OFF, parameters  existing `Strategy`
  Signal, entry, SL, TP         existing `TradeProposal`
  Order, retcode, fill          existing `TradeOrder`
  Position, P/L                 existing `Position`
  Daily/weekly risk             existing risk snapshots
  Candles                       existing `MarketSnapshot`; add H4
  Setups and blocked signals    **new table `StrategySetup`**

### StrategySetup (new)

-   strategy, version, symbol, direction, final state
-   unique setup key, sweep candle time, signal candle time
-   H4/H1 trend values and M15/M5 channel values
-   swept level, sweep extreme, penetration distance
-   structure type, broken level, break candle time
-   ADX, ATR, spread, score components
-   entry, SL, TP, planned RR
-   reason codes
-   linked proposal, when one was created
-   hypothetical result in R, when the signal was blocked

Every position must be traceable to its strategy (position -> order ->
proposal -> strategy). Store times in UTC; the dashboard shows Bangladesh
time. Use `Decimal` for money, price and volume.

## 17. Code structure

``` text
apps/worker/app/
  market/structure.py            swings, sweep, BOS/CHoCH (pure functions)
  strategy/ema_smart.py          the strategy: rules, setup state, evidence
  strategy/registry.py           register it ahead of Ema-20-Low-High
  risk/                          per-strategy limits
  main.py                        H4 candles, priority, blocked signals
apps/worker/backtest/            variants, costs, report
apps/worker/tests/               unit and integration tests
apps/api/                        StrategySetup table, results per strategy
apps/web/                        ON/OFF, results per strategy
```

The strategy must not import broker or order code. The backtest and the
worker must run the same strategy class.

### Strategy service flow

``` text
1. Load active config for symbol and strategy version.
2. Fetch H4/H1/M15/M5 candles and latest tick.
3. Validate freshness, gaps, and completed-candle boundaries.
4. Calculate indicators.
5. Determine H4/H1 trend alignment.
6. Detect EMA channel pullback.
7. Detect recent M15 liquidity sweep.
8. Look for a post-sweep M5 BOS/CHoCH.
9. Confirm M5 EMA channel close.
10. Apply ADX, spread, volatility, and session filters.
11. Calculate structure-based SL and the 2R TP.
12. Calculate and store the score (information only).
13. Obtain broker-calculated loss and safe volume.
14. Run strategy limits, account limits, open-position and margin guards.
15. Persist signal and execution request before sending.
16. Submit once using idempotency key.
17. Reconcile broker result; never blindly retry an ambiguous order.
18. Persist trade and monitor position.
19. If the signal was not traded for any reason, store it as BLOCKED with the reason.
```

## 18. Analytics and performance measurement

### Comparing the two strategies

The Reports page shows `Ema-Smart-Strategy` and `Ema-20-Low-High` side by
side, per instrument and over the same dates. The History page shows each
trade's strategy.

Compare in **R, not in dollars**: the existing strategy risks 2% per trade
and the new one 0.25%, so equally good trades differ about eightfold in
money. Do not name a winner before each has at least 30 closed trades on the
instrument; even that is only an indication.

### Breakdowns

Report separately by strategy version, instrument, direction, session,
BOS or CHoCH, score bucket, and month.

### Required metrics

-   number of trades, win rate, profit factor
-   average win, average loss and expectancy in R
-   maximum drawdown in R, longest losing run
-   average holding time
-   commission, swap, spread and slippage impact
-   number of blocked signals and their hypothetical R

Definitions:

``` text
Win Rate = winning closed trades / all closed trades

Profit Factor = gross profit / absolute gross loss

Expectancy (R) =
  (win rate × average win R)
  - (loss rate × average loss R)
```

Do not optimize for win rate alone. A strategy with a higher win rate
may still have worse expectancy or drawdown.

## 19. Backtesting and validation plan

### Data and simulation

-   Use quality historical tick data where available.
-   Spread: the recorded spread of each candle, and never less than the
    typical spread of the instrument.
-   Commission and swap: the broker's current values for the symbol.
-   Slippage: 50% of the spread on every market fill, including stops. Repeat
    the final result with 100% to see whether it survives.
-   Execution delay: fill at the open of the first M1 candle after the signal
    candle closes. Where M1 history is missing, use the next M5 open.
-   Use the same candle-close and event-sequencing rules as live
    trading.
-   Prevent look-ahead bias, survivorship bias, and duplicate signals.
-   Model broker symbol specifications and volume constraints.
-   Test both long and short sides separately.

### Dataset split

Use all M5 history the broker provides (about 17 months for Gold and 11 for
Bitcoin in December 2026), split by time:

-   60% development
-   20% validation
-   20% untouched final test, used once

### Trade count comes first

Before tuning anything, report how many setups reach each step and how many
trades remain. This strategy has many mandatory conditions and may trade
very rarely. If the full version gives fewer than 150 trades across both
instruments, stop and review the rules with the owner. The final 20% would
then hold fewer than the 30 trades the acceptance criteria need.

### Compare variants

  Variant   Rules
  --------- --------------------------------------------------------
  0         Existing `Ema-20-Low-High`, for reference
  A         H4/H1 trend + M15 pullback + M5 EMA close
  B         A + M15 liquidity sweep
  C         B + M5 BOS/CHoCH
  D         C + ADX and ATR filters (the full strategy)

Each step adds one idea, so its effect can be seen. All variants must use
identical data, costs and risk model.

In A and B the entry is only the **first** M5 close beyond the band: the
candle before it closed inside. Otherwise they would re-enter on every candle
of a move. A has no sweep, so it uses the lowest
low (BUY) or highest high (SELL) of the last 8 M15 candles for the stop.
Compare expectancy, profit factor, drawdown, trade count, and stability ---
not just win rate.

### Demo forward test

After the owner has reviewed the backtest, switch the strategy ON in
Settings next to the existing one. Run it on demo for at least 8 weeks and 30
closed trades, whichever is later. A fixed trade count alone is
not proof of robustness.

## 20. Testing requirements

### Unit tests

-   EMA values and index/timestamp alignment
-   ATR and Wilder ADX against reference values
-   swing confirmation without future data
-   liquidity sweep rules
-   BOS/CHoCH state transitions
-   pullback expiry
-   scoring and mandatory filter behavior
-   SL/TP and RR calculations
-   volume rounding and risk cap
-   duplicate signal prevention
-   pullback and sweep on one candle; structure break and EMA close on one
    candle
-   each way a setup can end without a trade
-   same signals from the backtest and the worker on the same candles

### Integration tests

-   both strategies signal together: only the new one trades
-   new strategy fails risk checks: the existing one may trade
-   an open position blocks both, and the blocked signal is stored
-   each strategy switched ON/OFF without affecting the other
-   the EMA-band exit ignores positions of the new strategy
-   0.25% risk applies to the new strategy only, also when the volume is
    recalculated at execution
-   an order is accepted at a live reward/risk of 1.9 and rejected at 1.7
-   Friday close: Gold of the new strategy is closed; Bitcoin and the existing
    strategy's Gold trades are not
-   a signal blocked by an account limit is stored with its reason
-   MT5 disconnected
-   stale or missing candles
-   invalid symbol
-   market closed
-   spread above threshold
-   invalid stop distance
-   insufficient margin
-   partial fill
-   order rejected
-   request timeout after order submission
-   duplicate request ID
-   process restart with open positions
-   broker position differs from local database

### Acceptance criteria

Do not enable live execution until:

1.  No known look-ahead bias remains in signal generation.
2.  Historical results include spread, commission, swap and slippage.
3.  The final out-of-sample test has at least 30 trades, expectancy of at
    least +0.10R, a profit factor of at least 1.2, and a drawdown of no more
    than 15R.
4.  Development and validation periods are both positive, and small
    parameter changes do not turn the result negative.
5.  Demo execution matches the expected signals and risk.
6.  Reconciliation and emergency-stop tests pass.
7.  Kill switch and monitoring are operational.
8.  The owner has approved live trading explicitly.

These criteria do not guarantee future profitability.

## 21. Operational controls

-   Separate `BACKTEST`, `DEMO`, and `LIVE` modes.
-   Default to `DEMO`; require explicit configuration and manual
    confirmation for live mode.
-   Use the existing kill switch and the per-instrument switches, plus the
    ON/OFF switch of each strategy.
-   Keep secrets outside source control.
-   Log every signal, rejection, order request, broker response, and
    state transition.
-   Alert on MT5 disconnection, repeated errors, daily loss limit,
    and reconciliation mismatch.
-   On restart, reconcile account, orders, deals, and positions before
    allowing new entries.
-   Use UTC timestamps in storage; convert to session timezones only for
    session logic and display.

## 22. Implementation sequence

**Phase 1 --- backtest only (no orders)**

1.  Add H4 candles; validate the indicators.
2.  Implement swings, sweep, BOS/CHoCH and the setup rules, with tests.
3.  Add stop, target and the recorded score.
4.  Extend the backtest with costs and variants 0 and A--D.
5.  Report the results. **The owner decides whether to continue.**

**Phase 2 --- demo, next to the existing strategy**

6.  Register the strategy, switched OFF, with its own ON/OFF in Settings.
7.  Add per-strategy risk limits (also at execution), priority, blocked
    signals and the Friday close.
8.  Add the `StrategySetup` table and results per strategy.
9.  Pass the integration tests; the owner switches it ON.

**Phase 3 --- live**

10. Only after the acceptance criteria and explicit owner approval.

## 23. Developer instructions

-   Treat this document as the requirements source for the new strategy.
-   First inspect the existing codebase; do not rewrite working
    infrastructure without a reason.
-   Do not change the behaviour of `Ema-20-Low-High`; its tests must keep
    passing unchanged.
-   Reuse the worker's MT5 code and the PostgreSQL tables.
-   Keep strategy logic independent from broker execution code.
-   Use typed Python in the worker, strict TypeScript with Zod validation in
    the API, and structured logging.
-   Use decimal-safe arithmetic for money and volume.
-   Every rejection must include a stable reason code.
-   Every order must have an idempotency key and reconciliation path.
-   Never use incomplete candles for signals.
-   The score is information only; it never decides a trade.
-   Do not enable live trading by default.
-   Deliver unit tests, integration tests, migration files, environment
    examples, and setup instructions with the implementation.

------------------------------------------------------------------------

**End of specification**

**Strategy status:** Proposed / unvalidated\
**Status 2026-12-28:** Phase 1 and Phase 2 are built. The owner switched both
strategies ON for DEMO on this day, before the acceptance gate was met.

Backtest with spread, slippage and swap (full strategy, variant D):

| Period                  | Gold                         | Bitcoin                       |
| ----------------------- | ---------------------------- | ----------------------------- |
| Development (first 60%) | 10 trades, 20.0% win, -6.8R  | 14 trades, 28.6% win, -2.6R   |
| Validation (next 20%)   | 1 trade, -1.0R               | 1 trade, -1.0R                |
| Last 183 days           | 3 trades, 66.7% win, +2.9R   | 13 trades, 53.8% win, +7.8R   |

The last 183 days overlap the other two rows. The number of trades is far below the
150 this specification asks for, so none of these results is proof in either direction.

**Next step:** the demo forward test, comparing both strategies in Reports.\
**Live trading:** Disabled until manual approval and validation
