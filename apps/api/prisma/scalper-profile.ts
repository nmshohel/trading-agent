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

/** Risk profile for 5–7 trades/day across Gold, Silver and BTC. */
export const SCALPER_RISK_PROFILE = {
  riskPercent: "0.50",
  dailyLossLimit: "2.00",
  weeklyLossLimit: "5.00",
  maxPositions: 3,
  maxDailyTrades: 7,
  maxPendingProposals: 3,
  minRewardRisk: "2.00",
  approvalExpirySeconds: 60,
};
