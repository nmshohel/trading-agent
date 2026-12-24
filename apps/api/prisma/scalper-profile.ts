/** Shared SMC scalper defaults (used by seed.ts and apply-scalper-profile.ts). */
export const SMC_SCALPER_PARAMETERS = {
  symbols: ["XAUUSD", "XAGUSD", "BTCUSD"],
  biasTimeframe: "M15",
  setupTimeframe: "M5",
  entryTimeframe: "M3",
  emaFast: 21,
  emaMid: 50,
  emaSlow: 200,
  m5PullbackBars: 6,
  poiLookback: 48,
  m3TriggerLookback: 12,
  slBufferAtr: 0.3,
  minSlAtrM3: 0.8,
  maxSlAtrM5: 2.0,
  maxSpreadToRisk: 0.25,
  targetRewardRisk: 2.0,
  minScore: 4,
};

const SHARED_MTF = {
  symbols: ["XAUUSD", "XAGUSD", "BTCUSD"],
  biasTimeframe: "M15",
  setupTimeframe: "M5",
  entryTimeframe: "M3",
  slBufferAtr: 0.3,
  minSlAtrM3: 0.8,
  maxSlAtrM5: 2.0,
  maxSpreadToRisk: 0.25,
  targetRewardRisk: 2.0,
  minScore: 3,
};

/** Shared ICT Killzone settings for both saved models. */
const ICT_KILLZONE = {
  ...SHARED_MTF,
  slBufferAtr: 0.25,
  maxSlAtrM5: 3.0,
  minScore: 2,
  killzones: "7-10,12-15",
  requireBias: true,
  targetMode: "fixed",
};

/**
 * Multi-symbol M3-entry strategies (worker priority order). `isActive` reflects the
 * 90-day replay backtest (Gold/Silver 89 days, BTC 69 days, 2R targets):
 *   cisd_v1         +10.0R / 125 trades (36.0% win, max DD 13R)   -> off (owner, 2026-12-21)
 *     with slBufferAtr 0.45 (2026-12-11 rerun): +17R / 103 trades
 *     (38.8% win, max DD 7R); 0.45-0.8 all give DD 7R, so 0.45 is used.
 *   cisd_v1 + smc_scalper_v1 together: +1.0R / 155 trades (2.38/day, max DD 20R)
 *   smc_scalper_v1   +1.0R /  44 trades (and -8R when run with CISD) -> off (owner, 2026-12-21)
 *   turtle_soup_v1  negative in every 30- and 90-day run           -> off
 *   crt_v1          negative in every 90-day run                    -> off
 * Owner choice 2026-12-24: only Ema-20-Low-High is active; everything else is off.
 * Toggle any of them from the Settings page.
 */
export const MULTI_SYMBOL_STRATEGIES: Array<{
  name: string;
  isActive: boolean;
  /** Strategy row timeframe; defaults to "M3" (the M3-entry strategies). */
  timeframe?: string;
  parameters: Record<string, unknown>;
}> = [
  // ICT Killzone (Silver Bullet / 2022 model): session liquidity sweep -> M5 MSS
  // -> FVG retrace, London 07-10 / NY 12-15 UTC. 88-day replay (XAU/XAG/EUR/GBP,
  // 2026-12-18): fixed 1R 17 trades 64.7% win +5R DD 3R (Gold alone 11 trades
  // 81.8% win); fixed 1.5R 16 trades 56% win +6.5R. Small sample: forward-test on demo.
  // Only one of the two models should be active at a time (they share the setups).
  // `symbols` here IS enforced by these strategies (base-symbol prefix match).
  {
    // Model 1: Gold only, fixed 1R -> highest win rate
    name: "ict_killzone_gold_1r",
    isActive: false,
    parameters: { ...ICT_KILLZONE, symbols: ["XAUUSD"], targetRewardRisk: 1.0 },
  },
  {
    // Model 2: Gold/Silver/EUR/GBP, fixed 1.5R -> most total R
    name: "ict_killzone_1_5r",
    isActive: false,
    parameters: {
      ...ICT_KILLZONE,
      symbols: ["XAUUSD", "XAGUSD", "EURUSD", "GBPUSD"],
      targetRewardRisk: 1.5,
    },
  },
  {
    // Ema-21-144 (owner spec): Gold M5 EMA21/EMA144 cross, London + NY only, exit on an
    // M5 close back through EMA21 (worker indicator-exit job). Protective SL beyond
    // EMA144 (required for sizing); TP parked at 10R. 88-day replay (2026-12-21, 0.01
    // lot): 105 trades, 29.5% win, +$54.62, PF 1.11, max DD $127.18. Off since 2026-12-24.
    name: "Ema-21-144",
    isActive: false,
    timeframe: "M5",
    parameters: {
      symbols: ["XAUUSD"],
      entryTimeframe: "M5",
      emaFast: 21,
      emaSlow: 144,
      stopBufferAtr: 0.5,
      minStopAtr: 1.0,
      maxSpreadToRisk: 0.25,
      targetRewardRisk: 10.0,
    },
  },
  {
    // Ema-20-Low-High (owner spec): Gold M5 channel of EMA20(high) / EMA20(low), London/NY
    // overlap (12-16 UTC) only, with the M15 trend (close > EMA50 > EMA200, EMA50 rising;
    // mirror for SELL). BUY on the first close above EMA20(high), SELL on the first close
    // below EMA20(low); exit on an M5 close beyond the opposite band (worker
    // indicator-exit job). Protective SL beyond the opposite band (1 ATR buffer, >= 1.5
    // ATR); TP parked at 10R. 88-day Gold replay (2026-12-24): 81 trades, 34.6% win,
    // +15.87R, PF 1.51, max DD 11.1R (without the M15 filter: 242 trades, -4.78R).
    // Enabled by the owner 2026-12-24 (DEMO).
    name: "Ema-20-Low-High",
    isActive: true,
    timeframe: "M5",
    parameters: {
      symbols: ["XAUUSD"],
      entryTimeframe: "M5",
      emaPeriod: 20,
      sessions: ["LONDON_NY_OVERLAP"],
      freshBreak: true,
      m15Trend: "strict",
      stopBufferAtr: 1.0,
      minStopAtr: 1.5,
      maxSpreadToRisk: 0.25,
      targetRewardRisk: 10.0,
    },
  },
  { name: "smc_scalper_v1", isActive: false, parameters: SMC_SCALPER_PARAMETERS },
  {
    name: "cisd_v1",
    isActive: false,
    parameters: {
      ...SHARED_MTF,
      slBufferAtr: 0.45, // wider SL beyond the swept extreme (fewer stop hunts)
      triggerLookback: 12,
      minRun: 2,
      sweepLookback: 30,
    },
  },
  {
    name: "turtle_soup_v1",
    isActive: false,
    parameters: { ...SHARED_MTF, sweepWindow: 10, maxSweepAtr: 1.0, swingBars: 20 },
  },
  {
    name: "crt_v1",
    isActive: false,
    parameters: { ...SHARED_MTF, minRangeAtr: 1.0, maxRangeAtr: 3.0, maxSweepFrac: 0.5 },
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
