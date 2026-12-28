/** Per-strategy numbers derived from positions: worker limits and the comparison report. */

type Num = { toString(): string } | number | string | null | undefined;
const num = (v: Num): number => {
  const n = Number(v?.toString() ?? 0);
  return Number.isFinite(n) ? n : 0;
};

/** Prisma include: the order that opened a position leads to its proposal and strategy. */
export const POSITION_STRATEGY_INCLUDE = {
  orders: {
    where: { actionType: "OPEN" as const, proposalId: { not: null } },
    orderBy: { createdAt: "asc" as const },
    take: 1,
    select: {
      stopLoss: true,
      proposal: { select: { strategy: { select: { id: true, name: true } } } },
    },
  },
};

export interface OpeningOrder {
  stopLoss: Num;
  proposal: { strategy: { id: string; name: string } } | null;
}

export interface StrategyPosition {
  symbol: string;
  profit: Num;
  commission: Num;
  swap: Num;
  openedAt: Date;
  closedAt: Date | null;
  orders: OpeningOrder[];
}

export interface StrategyStats {
  dayPnl: string;
  weekPnl: string;
  tradesToday: Record<string, number>;
  lossStreakToday: Record<string, number>;
}

/** Monday 00:00 UTC of the week of `now`. */
export function utcStartOfWeek(now: Date): Date {
  const day = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate());
  return new Date(day - ((now.getUTCDay() + 6) % 7) * 86_400_000);
}

/**
 * Trades today, losing streak today and day/week P/L (floating included) per strategy.
 * `positions` = open ones plus those closed since the start of the week.
 */
export function computeStrategyStats(
  strategyIds: string[],
  positions: StrategyPosition[],
  now: Date,
): Record<string, StrategyStats> {
  const dayStart = new Date(
    Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()),
  );
  const weekStart = utcStartOfWeek(now);
  const out: Record<string, StrategyStats> = {};
  for (const id of strategyIds) {
    let day = 0;
    let week = 0;
    const tradesToday: Record<string, number> = {};
    const lossStreakToday: Record<string, number> = {};
    const own = positions
      .filter((p) => p.orders[0]?.proposal?.strategy.id === id)
      .sort((a, b) => (a.closedAt?.getTime() ?? 0) - (b.closedAt?.getTime() ?? 0));
    for (const p of own) {
      const net = num(p.profit) + num(p.commission) + num(p.swap);
      if (p.closedAt === null || p.closedAt >= dayStart) day += net;
      if (p.closedAt === null || p.closedAt >= weekStart) week += net;
      if (p.openedAt >= dayStart) {
        tradesToday[p.symbol] = (tradesToday[p.symbol] ?? 0) + 1;
      }
      if (p.closedAt !== null && p.closedAt >= dayStart) {
        lossStreakToday[p.symbol] = net < 0 ? (lossStreakToday[p.symbol] ?? 0) + 1 : 0;
      }
    }
    out[id] = {
      dayPnl: day.toFixed(4),
      weekPnl: week.toFixed(4),
      tradesToday,
      lossStreakToday,
    };
  }
  return out;
}

/** Result in R: price move over the distance to the stop the order was sent with. */
export function tradeR(input: {
  side: "BUY" | "SELL";
  openPrice: Num;
  closePrice: Num;
  initialStop: Num;
}): number | null {
  const { side, openPrice, closePrice, initialStop } = input;
  if (closePrice == null || initialStop == null) return null;
  const risk = Math.abs(num(openPrice) - num(initialStop));
  if (risk <= 0 || num(initialStop) <= 0 || num(closePrice) <= 0) return null;
  const move = num(closePrice) - num(openPrice);
  return (side === "BUY" ? move : -move) / risk;
}

export interface ComparableTrade {
  symbol: string;
  net: number;
  strategyName: string | null;
  r: number | null;
}

export interface BlockedSignals {
  strategyName: string;
  symbol: string;
  blocked: number;
  /** Sum of the hypothetical results known so far; null when there are none. */
  blockedR: number | null;
}

export interface StrategyReportRow {
  strategyName: string;
  symbol: string;
  trades: number;
  wins: number;
  winRatePercent: number;
  netPnl: string;
  tradesWithR: number;
  totalR: number;
  averageR: number | null;
  maxDrawdownR: number;
  blocked: number;
  blockedR: number | null;
}

/** One row per strategy and symbol. `trades` must be ordered by closing time. */
export function compareStrategies(
  trades: ComparableTrade[],
  blocked: BlockedSignals[] = [],
): StrategyReportRow[] {
  const groups = new Map<
    string,
    { name: string; symbol: string; trades: ComparableTrade[]; blocked?: BlockedSignals }
  >();
  const group = (name: string, symbol: string) => {
    const key = `${name}|${symbol}`;
    let g = groups.get(key);
    if (!g) groups.set(key, (g = { name, symbol, trades: [] }));
    return g;
  };
  for (const t of trades) {
    group(t.strategyName ?? "Manual / unknown", t.symbol).trades.push(t);
  }
  for (const b of blocked) group(b.strategyName, b.symbol).blocked = b;

  return [...groups.values()]
    .map((g) => {
      let total = 0;
      let peak = 0;
      let drawdown = 0;
      const rs = g.trades.flatMap((t) => (t.r === null ? [] : [t.r]));
      for (const r of rs) {
        total += r;
        peak = Math.max(peak, total);
        drawdown = Math.max(drawdown, peak - total);
      }
      const wins = g.trades.filter((t) => t.net > 0).length;
      const n = g.trades.length;
      return {
        strategyName: g.name,
        symbol: g.symbol,
        trades: n,
        wins,
        winRatePercent: n > 0 ? Number(((wins / n) * 100).toFixed(1)) : 0,
        netPnl: g.trades.reduce((s, t) => s + t.net, 0).toFixed(2),
        tradesWithR: rs.length,
        totalR: Number(total.toFixed(2)),
        averageR: rs.length > 0 ? Number((total / rs.length).toFixed(3)) : null,
        maxDrawdownR: Number(drawdown.toFixed(2)),
        blocked: g.blocked?.blocked ?? 0,
        blockedR: g.blocked?.blockedR ?? null,
      };
    })
    .sort(
      (a, b) =>
        a.strategyName.localeCompare(b.strategyName) || a.symbol.localeCompare(b.symbol),
    );
}
