import { describe, expect, it } from "vitest";
import {
  compareStrategies,
  computeStrategyStats,
  tradeR,
  utcStartOfWeek,
  type StrategyPosition,
} from "../src/lib/strategyStats.js";

const NOW = new Date("2026-12-30T12:00:00Z"); // Wednesday

function pos(
  strategyId: string,
  profit: number,
  openedAt: string,
  closedAt: string | null,
  symbol = "XAUUSDm",
): StrategyPosition {
  return {
    symbol,
    profit,
    commission: -1,
    swap: 0,
    openedAt: new Date(openedAt),
    closedAt: closedAt ? new Date(closedAt) : null,
    orders: [
      { stopLoss: 1, proposal: { strategy: { id: strategyId, name: strategyId } } },
    ],
  };
}

describe("strategy statistics", () => {
  it("starts the week on Monday UTC", () => {
    expect(utcStartOfWeek(NOW).toISOString()).toBe("2026-12-28T00:00:00.000Z");
    expect(utcStartOfWeek(new Date("2027-01-03T23:00:00Z")).toISOString()).toBe(
      "2026-12-28T00:00:00.000Z",
    );
  });

  it("keeps day, week, trades and losing streak apart per strategy", () => {
    const stats = computeStrategyStats(
      ["smart", "ema", "idle"],
      [
        pos("smart", -9, "2026-12-29T08:00:00Z", "2026-12-29T09:00:00Z"), // week only
        pos("smart", -19, "2026-12-30T09:00:00Z", "2026-12-30T10:00:00Z"),
        pos("smart", 11, "2026-12-30T06:00:00Z", "2026-12-30T07:00:00Z"),
        pos("smart", -4, "2026-12-30T11:00:00Z", null), // floating
        pos("ema", 100, "2026-12-30T06:00:00Z", "2026-12-30T07:00:00Z"),
      ],
      NOW,
    );
    expect(stats.smart).toEqual({
      dayPnl: "-15.0000",
      weekPnl: "-25.0000",
      tradesToday: { XAUUSDm: 3 },
      lossStreakToday: { XAUUSDm: 1 },
    });
    expect(stats.ema?.dayPnl).toBe("99.0000");
    expect(stats.idle).toEqual({
      dayPnl: "0.0000",
      weekPnl: "0.0000",
      tradesToday: {},
      lossStreakToday: {},
    });
  });

  it("measures a trade in R against its first stop", () => {
    const base = { openPrice: "100", closePrice: "104", initialStop: "98" };
    expect(tradeR({ side: "BUY", ...base })).toBe(2);
    expect(
      tradeR({ side: "SELL", openPrice: "100", closePrice: "102", initialStop: "102" }),
    ).toBe(-1);
    expect(tradeR({ side: "BUY", ...base, initialStop: null })).toBeNull();
  });

  it("compares strategies per symbol, with signals that were not traded", () => {
    const t = (strategyName: string | null, r: number | null, net: number) => ({
      symbol: "XAUUSDm",
      strategyName,
      r,
      net,
    });
    const rows = compareStrategies(
      [t("B", 2, 20), t("B", -1, -10), t("B", -1, -10), t("A", 1, 5), t(null, null, 3)],
      [
        { strategyName: "B", symbol: "XAUUSDm", blocked: 4, blockedR: 1.5 },
        { strategyName: "B", symbol: "BTCUSDm", blocked: 1, blockedR: null },
      ],
    );
    expect(rows.map((r) => [r.strategyName, r.symbol])).toEqual([
      ["A", "XAUUSDm"],
      ["B", "BTCUSDm"],
      ["B", "XAUUSDm"],
      ["Manual / unknown", "XAUUSDm"],
    ]);
    expect(rows[2]).toMatchObject({
      trades: 3,
      wins: 1,
      winRatePercent: 33.3,
      totalR: 0,
      averageR: 0,
      maxDrawdownR: 2,
      blocked: 4,
      blockedR: 1.5,
    });
    expect(rows[1]).toMatchObject({ trades: 0, averageR: null, blocked: 1 });
    expect(rows[3]).toMatchObject({ tradesWithR: 0, averageR: null });
  });
});
