"use client";

import { useQuery } from "@tanstack/react-query";
import { AppShell } from "@/components/AppShell";
import { StrategyBadge } from "@/components/StrategyBadge";

interface ClosedPosition {
  id: string;
  brokerPositionId: string;
  strategyName?: string | null;
  symbol: string;
  side: "BUY" | "SELL";
  volume: string;
  openPrice: string;
  closePrice: string | null;
  profit: string;
  commission: string;
  swap: string;
  accountCurrency?: string;
  usdEquivalent: { profit: string };
  openedAt: string;
  closedAt: string | null;
}

/** Instrument name for a broker symbol (XAUUSDm -> Gold), like the worker's profiles. */
function instrumentOf(symbol: string): { label: string; className: string } {
  const s = symbol.toUpperCase();
  if (s.startsWith("XAU") || s.startsWith("GOLD")) {
    return { label: "Gold", className: "bg-amber-500/15 text-amber-300" };
  }
  if (s.startsWith("BTC") || s.startsWith("XBT")) {
    return { label: "BTC", className: "bg-orange-500/15 text-orange-300" };
  }
  if (s.startsWith("XAG") || s.startsWith("SILVER")) {
    return { label: "Silver", className: "bg-slate-400/15 text-slate-200" };
  }
  return { label: symbol, className: "bg-slate-800 text-slate-300" };
}

// Bangladesh Standard Time (UTC+6, no daylight saving)
const BD_TIME = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Dhaka",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

/** "2026-12-25 19:05:00" in Bangladesh time from an ISO timestamp. */
function bdTime(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  const part = (type: Intl.DateTimeFormatPartTypes) =>
    BD_TIME.formatToParts(date).find((x) => x.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")} ${part("hour")}:${part("minute")}:${part("second")}`;
}

/** How long the trade was open, e.g. "2h 15m" or "45m". */
function heldFor(openedAt: string, closedAt: string | null): string {
  if (!closedAt) return "—";
  const minutes = Math.round((Date.parse(closedAt) - Date.parse(openedAt)) / 60000);
  if (!Number.isFinite(minutes) || minutes < 0) return "—";
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor((minutes % 1440) / 60);
  const mins = minutes % 60;
  if (days > 0) return `${days}d ${hours}h`;
  return hours > 0 ? `${hours}h ${mins}m` : `${mins}m`;
}

interface OrderItem {
  id: string;
  actionType: "OPEN" | "CLOSE";
  symbol: string;
  side: "BUY" | "SELL";
  volume: string;
  entryPrice: string | null;
  fillingMode: string | null;
  retcode: number | null;
  brokerComment: string | null;
  status: string;
  createdAt: string;
}

export default function TradeHistoryPage() {
  const closedQuery = useQuery<{ positions: ClosedPosition[] }>({
    queryKey: ["positions", "CLOSED"],
    queryFn: async () => {
      const res = await fetch("/api/v1/positions?status=CLOSED&limit=100", {
        credentials: "include",
      });
      if (!res.ok) throw new Error("Failed");
      return res.json() as Promise<{ positions: ClosedPosition[] }>;
    },
    retry: false,
  });

  const ordersQuery = useQuery<{ orders: OrderItem[] }>({
    queryKey: ["orders"],
    queryFn: async () => {
      const res = await fetch("/api/v1/orders?limit=100", {
        credentials: "include",
      });
      if (!res.ok) throw new Error("Failed");
      return res.json() as Promise<{ orders: OrderItem[] }>;
    },
    retry: false,
  });

  return (
    <AppShell>
      <div className="mx-auto max-w-6xl px-6 py-8 space-y-8">
        <div>
          <h1 className="text-2xl font-bold">Trade History</h1>
          <p className="text-xs text-slate-400">
            Reconciled closed positions, broker retcodes, commissions, and swaps
          </p>
        </div>

        <section className="space-y-3">
          <h2 className="text-sm font-semibold text-slate-300">
            Closed Positions
          </h2>
          <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/60">
            <table className="w-full text-left text-xs font-mono">
              <thead className="border-b border-slate-800 text-slate-400">
                <tr>
                  <th className="px-4 py-2.5">Ticket</th>
                  <th className="px-4 py-2.5">Instrument</th>
                  <th className="px-4 py-2.5">Strategy</th>
                  <th className="px-4 py-2.5">Side</th>
                  <th className="px-4 py-2.5">Vol</th>
                  <th className="px-4 py-2.5">Entry (BD time)</th>
                  <th className="px-4 py-2.5">Exit (BD time)</th>
                  <th className="px-4 py-2.5">Held</th>
                  <th className="px-4 py-2.5">Open / Close</th>
                  <th className="px-4 py-2.5">Comm / Swap</th>
                  <th className="px-4 py-2.5">Profit</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70">
                {(closedQuery.data?.positions ?? []).map((p) => {
                  const inst = instrumentOf(p.symbol);
                  return (
                    <tr key={p.id}>
                      <td className="px-4 py-2.5">#{p.brokerPositionId}</td>
                      <td className="px-4 py-2.5 whitespace-nowrap">
                        <span
                          className={`rounded px-2 py-0.5 font-semibold ${inst.className}`}
                        >
                          {inst.label}
                        </span>{" "}
                        <span className="text-slate-500">{p.symbol}</span>
                      </td>
                      <td className="px-4 py-2.5">
                        <StrategyBadge name={p.strategyName} />
                      </td>
                      <td className="px-4 py-2.5">{p.side}</td>
                      <td className="px-4 py-2.5">{p.volume}</td>
                      <td className="px-4 py-2.5 whitespace-nowrap">
                        {bdTime(p.openedAt)}
                      </td>
                      <td className="px-4 py-2.5 whitespace-nowrap">
                        {bdTime(p.closedAt)}
                      </td>
                      <td className="px-4 py-2.5 whitespace-nowrap">
                        {heldFor(p.openedAt, p.closedAt)}
                      </td>
                      <td className="px-4 py-2.5">
                        {p.openPrice} → {p.closePrice ?? "—"}
                      </td>
                      <td className="px-4 py-2.5">
                        {p.commission} / {p.swap}
                      </td>
                      <td
                        className={`px-4 py-2.5 font-bold ${
                          Number(p.profit) >= 0
                            ? "text-emerald-400"
                            : "text-rose-400"
                        }`}
                      >
                        {p.profit} {p.accountCurrency ?? "USC"} ($
                        {p.usdEquivalent.profit})
                      </td>
                    </tr>
                  );
                })}
                {(closedQuery.data?.positions ?? []).length === 0 && (
                  <tr>
                    <td
                      colSpan={11}
                      className="px-4 py-6 text-center text-slate-500"
                    >
                      No closed trades yet.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </section>

        <section className="space-y-3">
          <h2 className="text-sm font-semibold text-slate-300">
            Broker Orders &amp; Retcodes
          </h2>
          <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/60">
            <table className="w-full text-left text-xs font-mono">
              <thead className="border-b border-slate-800 text-slate-400">
                <tr>
                  <th className="px-4 py-2.5">Time (BD time)</th>
                  <th className="px-4 py-2.5">Action</th>
                  <th className="px-4 py-2.5">Side / Vol</th>
                  <th className="px-4 py-2.5">Fill</th>
                  <th className="px-4 py-2.5">Retcode</th>
                  <th className="px-4 py-2.5">Status</th>
                  <th className="px-4 py-2.5">Comment</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70">
                {(ordersQuery.data?.orders ?? []).map((o) => (
                  <tr key={o.id}>
                    <td className="px-4 py-2.5">
                      {bdTime(o.createdAt)}
                    </td>
                    <td className="px-4 py-2.5">{o.actionType}</td>
                    <td className="px-4 py-2.5">
                      {o.side} {o.volume}
                    </td>
                    <td className="px-4 py-2.5">{o.entryPrice ?? "—"}</td>
                    <td className="px-4 py-2.5">{o.retcode ?? "—"}</td>
                    <td className="px-4 py-2.5">{o.status}</td>
                    <td className="px-4 py-2.5 text-slate-400">
                      {o.brokerComment ?? "—"}
                    </td>
                  </tr>
                ))}
                {(ordersQuery.data?.orders ?? []).length === 0 && (
                  <tr>
                    <td
                      colSpan={7}
                      className="px-4 py-6 text-center text-slate-500"
                    >
                      No orders submitted yet.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </AppShell>
  );
}
