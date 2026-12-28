"use client";

import { useQuery } from "@tanstack/react-query";
import { AppShell } from "@/components/AppShell";
import { StrategyBadge } from "@/components/StrategyBadge";

interface StrategyRow {
  strategyName: string;
  symbol: string;
  trades: number;
  winRatePercent: number;
  netPnl: string;
  tradesWithR: number;
  totalR: number;
  averageR: number | null;
  maxDrawdownR: number;
  blocked: number;
  blockedR: number | null;
}

const signed = (n: number) => `${n > 0 ? "+" : ""}${n}`;
const tone = (n: number) => (n >= 0 ? "text-emerald-400" : "text-rose-400");

interface PerformanceReport {
  strategies?: StrategyRow[];
  accountCurrency: string;
  currencyScale: number;
  totalTrades: number;
  wins: number;
  losses: number;
  winRatePercent: number;
  netPnl: string;
  netPnlUsd: string;
  grossProfit: string;
  grossLoss: string;
  profitFactor: number | null;
  expectancy: string;
  maxDrawdown: string;
  maxDrawdownUsd: string;
  totalCommission: string;
  totalSwap: string;
  equityCurve: {
    closedAt: string;
    cumulativePnl: number;
    tradeNet: number;
  }[];
}

export default function ReportsPage() {
  const query = useQuery<{ report: PerformanceReport }>({
    queryKey: ["reports"],
    queryFn: async () => {
      const res = await fetch("/api/v1/reports/performance", {
        credentials: "include",
      });
      if (!res.ok) throw new Error("Failed");
      return res.json() as Promise<{ report: PerformanceReport }>;
    },
    retry: false,
  });

  const r = query.data?.report;

  return (
    <AppShell>
      <div className="mx-auto max-w-6xl px-6 py-8 space-y-6">
        <div>
          <h1 className="text-2xl font-bold">Performance Reports</h1>
          <p className="text-xs text-slate-400">
            Reconciled realized metrics including commissions and swaps
          </p>
        </div>

        {r && (
          <>
            <div className="grid grid-cols-2 md:grid-cols-4 gap-4 font-mono">
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <p className="text-xs text-slate-400">Net P/L</p>
                <p
                  className={`mt-1 text-xl font-bold ${
                    Number(r.netPnl) >= 0 ? "text-emerald-400" : "text-rose-400"
                  }`}
                >
                  {r.netPnl} {r.accountCurrency}
                </p>
                <p className="text-xs text-slate-400">≈ ${r.netPnlUsd} USD</p>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <p className="text-xs text-slate-400">Win Rate</p>
                <p className="mt-1 text-xl font-bold">{r.winRatePercent}%</p>
                <p className="text-xs text-slate-400">
                  {r.wins}W / {r.losses}L ({r.totalTrades} total)
                </p>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <p className="text-xs text-slate-400">Profit Factor</p>
                <p className="mt-1 text-xl font-bold">
                  {r.profitFactor ?? "—"}
                </p>
                <p className="text-xs text-slate-400">
                  Expectancy: {r.expectancy}
                </p>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <p className="text-xs text-slate-400">Max Drawdown</p>
                <p className="mt-1 text-xl font-bold text-rose-300">
                  {r.maxDrawdown} {r.accountCurrency}
                </p>
                <p className="text-xs text-slate-400">
                  ≈ ${r.maxDrawdownUsd} USD
                </p>
              </div>
            </div>

            <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 text-xs font-mono flex flex-wrap gap-6 text-slate-300">
              <span>Gross Profit: {r.grossProfit}</span>
              <span>Gross Loss: {r.grossLoss}</span>
              <span>Total Commission: {r.totalCommission}</span>
              <span>Total Swap: {r.totalSwap}</span>
            </div>

            <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-3">
              <div>
                <h2 className="text-sm font-semibold">Strategy Comparison</h2>
                <p className="text-xs text-slate-400">
                  Compare by R: 1R is the amount a trade risked to its first stop,
                  so strategies with different risk sizes are measured alike.
                </p>
              </div>
              {(r.strategies ?? []).length === 0 ? (
                <p className="text-xs text-slate-400">No closed trades yet.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs font-mono">
                    <thead className="border-b border-slate-800 text-slate-400">
                      <tr>
                        <th className="px-3 py-2">Strategy</th>
                        <th className="px-3 py-2">Symbol</th>
                        <th className="px-3 py-2">Trades</th>
                        <th className="px-3 py-2">Win rate</th>
                        <th className="px-3 py-2">Total R</th>
                        <th className="px-3 py-2">Average R</th>
                        <th className="px-3 py-2">Max DD (R)</th>
                        <th className="px-3 py-2">Net P/L</th>
                        <th className="px-3 py-2">Signals not traded</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/70">
                      {(r.strategies ?? []).map((s) => (
                        <tr key={`${s.strategyName}|${s.symbol}`}>
                          <td className="px-3 py-2">
                            <StrategyBadge name={s.strategyName} />
                          </td>
                          <td className="px-3 py-2">{s.symbol}</td>
                          <td className="px-3 py-2">{s.trades}</td>
                          <td className="px-3 py-2">
                            {s.trades > 0 ? `${s.winRatePercent}%` : "—"}
                          </td>
                          <td className={`px-3 py-2 font-bold ${tone(s.totalR)}`}>
                            {s.tradesWithR > 0 ? signed(s.totalR) : "—"}
                          </td>
                          <td className="px-3 py-2">
                            {s.averageR === null ? "—" : signed(s.averageR)}
                          </td>
                          <td className="px-3 py-2">
                            {s.tradesWithR > 0 ? s.maxDrawdownR : "—"}
                          </td>
                          <td className={`px-3 py-2 ${tone(Number(s.netPnl))}`}>
                            {s.netPnl} {r.accountCurrency}
                          </td>
                          <td className="px-3 py-2 text-slate-400">
                            {s.blocked}
                            {s.blockedR !== null &&
                              ` (would be ${signed(s.blockedR)}R)`}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-3">
              <h2 className="text-sm font-semibold">Equity Curve Points</h2>
              {r.equityCurve.length === 0 ? (
                <p className="text-xs text-slate-400">
                  Complete demo trades to populate the equity curve.
                </p>
              ) : (
                <div className="space-y-1.5 text-xs font-mono">
                  {r.equityCurve.map((pt, i) => (
                    <div
                      key={i}
                      className="flex items-center justify-between border-b border-slate-800/60 py-1"
                    >
                      <span className="text-slate-400">
                        {pt.closedAt.slice(0, 19).replace("T", " ")} UTC
                      </span>
                      <span
                        className={
                          pt.tradeNet >= 0
                            ? "text-emerald-400"
                            : "text-rose-400"
                        }
                      >
                        Trade: {pt.tradeNet >= 0 ? "+" : ""}
                        {pt.tradeNet}
                      </span>
                      <span className="font-semibold">
                        Cumulative: {pt.cumulativePnl} {r.accountCurrency}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </AppShell>
  );
}
