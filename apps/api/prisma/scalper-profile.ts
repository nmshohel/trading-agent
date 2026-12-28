/**
 * The worker's strategies. Owner choice 2026-12-28: Ema-Smart-Strategy runs beside
 * Ema-20-Low-High and has priority when both signal. Toggle them from the Settings page.
 */
export const MULTI_SYMBOL_STRATEGIES: Array<{
  name: string;
  isActive: boolean;
  /** Strategy row timeframe; defaults to "M3". */
  timeframe?: string;
  parameters: Record<string, unknown>;
}> = [
  {
    // Ema-20-Low-High (owner spec): M5 channel of EMA20(high) / EMA20(low). BUY on the
    // first close above EMA20(high), SELL on the first close below EMA20(low), with the M15
    // trend (close > EMA50 > EMA200, EMA50 rising; mirror for SELL); exit on an M5 close
    // beyond the opposite band (worker indicator-exit job). Protective SL beyond the
    // opposite band (1 ATR buffer, >= 1.5 ATR); TP parked at 10R.
    // Instruments and trading hours come only from the owner's Instruments & Sessions
    // setting (2026-12-25). The backtests used the London/NY overlap (12-16 UTC): 88-day
    // Gold replay (2026-12-24) 81 trades, 34.6% win, +15.87R, PF 1.51, max DD 11.1R;
    // 69-day BTC replay (2026-12-25) 83 trades, +14.13R, max DD 12.1R.
    // Enabled by the owner 2026-12-24 (DEMO).
    name: "Ema-20-Low-High",
    isActive: true,
    timeframe: "M5",
    parameters: {
      entryTimeframe: "M5",
      emaPeriod: 20,
      freshBreak: true,
      m15Trend: "strict",
      // Sideways filter: no entry while M15 ADX(14) < m15AdxMin (0 = off; switched from
      // Settings). Off by the owner 2026-12-25. Gold 100-day replay: 15 gave 53 trades,
      // +12.22R, max DD 6.3R vs 66 trades, +11.29R, 7.24R off; on BTC it lowered the R.
      m15AdxMin: 0,
      stopBufferAtr: 1.0,
      minStopAtr: 1.5,
      maxSpreadToRisk: 0.25,
      targetRewardRisk: 10.0,
    },
  },
  {
    // docs/ema20-smart-pullback-strategy-requirements.md. Its risk limits are fixed in the
    // worker (app/risk/strategy_limits.py). Switched on by the owner 2026-12-28 (DEMO) to
    // compare both live. 6-month replay to that day: Gold 3 trades, +2.9R; BTC 13, +7.8R.
    name: "Ema-Smart-Strategy",
    isActive: true,
    timeframe: "M5",
    parameters: { adxMin: 22, targetR: 2.0 },
  },
];

/** Risk profile for multi-symbol trading across Gold, Silver and BTC. */
export const SCALPER_RISK_PROFILE = {
  riskPercent: "0.50",
  dailyLossLimit: "10.00",
  weeklyLossLimit: "20.00",
  maxPositions: 3,
  maxDailyTrades: 10,
  maxPendingProposals: 3,
  minRewardRisk: "2.00",
  approvalExpirySeconds: 60,
};
