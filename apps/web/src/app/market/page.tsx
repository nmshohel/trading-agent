"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import {
  CandlestickChart,
  type ChartCandle,
} from "@/components/CandlestickChart";

type Timeframe = "M1" | "M3" | "M5" | "M15" | "H1";

const INSTRUMENTS = [
  { base: "XAUUSD", label: "Gold" },
  { base: "XAGUSD", label: "Silver" },
  { base: "BTCUSD", label: "Bitcoin" },
] as const;

type InstrumentBase = (typeof INSTRUMENTS)[number]["base"];

interface MarketSummaryResponse {
  quote: {
    symbol: string;
    bid: string;
    ask: string;
    spread: string;
    quoteTime: string;
  } | null;
  isStale: boolean;
  stalenessSeconds: number | null;
}

interface CandlesResponse {
  symbol: string;
  timeframe: Timeframe;
  count: number;
  candles: ChartCandle[];
}

export default function MarketOverviewPage() {
  const [timeframe, setTimeframe] = useState<Timeframe>("M3");
  const [base, setBase] = useState<InstrumentBase>("XAUUSD");

  // Broker symbols share a suffix per account type (e.g. XAUUSDc / XAGUSDc / BTCUSDc)
  const defaultQuery = useQuery<MarketSummaryResponse>({
    queryKey: ["market-default"],
    queryFn: async () => {
      const res = await fetch("/api/v1/market/xauusd", { credentials: "include" });
      if (!res.ok) throw new Error("Failed to load market summary");
      return res.json() as Promise<MarketSummaryResponse>;
    },
    retry: false,
    staleTime: 60_000,
  });
  const suffix = defaultQuery.data?.quote?.symbol?.slice(6) ?? "c";
  const symbol = `${base}${suffix}`;

  const marketQuery = useQuery<MarketSummaryResponse>({
    queryKey: ["market-quote", symbol],
    queryFn: async () => {
      const res = await fetch(
        `/api/v1/market/xauusd?symbol=${encodeURIComponent(symbol)}`,
        { credentials: "include" },
      );
      if (!res.ok) throw new Error("Failed to load market summary");
      return res.json() as Promise<MarketSummaryResponse>;
    },
    retry: false,
    refetchInterval: 5_000,
  });

  const candlesQuery = useQuery<CandlesResponse>({
    queryKey: ["market-candles", symbol, timeframe],
    queryFn: async () => {
      const res = await fetch(
        `/api/v1/market/xauusd/candles?symbol=${encodeURIComponent(symbol)}&timeframe=${timeframe}&limit=200`,
        { credentials: "include" },
      );
      if (!res.ok) throw new Error("Failed to load candles");
      return res.json() as Promise<CandlesResponse>;
    },
    retry: false,
    refetchInterval: 15_000,
  });

  return (
    <AppShell>
      {({ latestQuote }) => {
        // The SSE stream interleaves all symbols: only use it for the selected one
        const liveQuote =
          latestQuote && latestQuote.symbol === symbol ? latestQuote : null;
        const activeQuote = liveQuote ?? marketQuery.data?.quote ?? null;
        const isStale = liveQuote ? false : (marketQuery.data?.isStale ?? true);

        return (
          <div className="mx-auto max-w-6xl px-6 py-8 space-y-6">
            <div className="flex flex-wrap items-center justify-between gap-4">
              <div>
                <h1 className="text-2xl font-bold">
                  Market Overview — {symbol}
                </h1>
                <p className="text-xs text-slate-400">
                  Live quotes via SSE · M15/M5 analysis · M3 entries
                </p>
              </div>

              <div className="flex items-center gap-1 rounded-lg border border-slate-800 bg-slate-900 p-1">
                {INSTRUMENTS.map((inst) => (
                  <button
                    key={inst.base}
                    type="button"
                    onClick={() => setBase(inst.base)}
                    className={`rounded-md px-3 py-1 text-xs font-semibold transition ${
                      base === inst.base
                        ? "bg-sky-500 text-slate-950"
                        : "text-slate-400 hover:text-white"
                    }`}
                  >
                    {inst.label}
                  </button>
                ))}
              </div>

              <div className="flex items-center gap-1 rounded-lg border border-slate-800 bg-slate-900 p-1">
                {(["M3", "M5", "M15", "H1"] as const).map((tf) => (
                  <button
                    key={tf}
                    type="button"
                    onClick={() => setTimeframe(tf)}
                    className={`rounded-md px-3 py-1 text-xs font-semibold transition ${
                      timeframe === tf
                        ? "bg-amber-500 text-slate-950"
                        : "text-slate-400 hover:text-white"
                    }`}
                  >
                    {tf}
                  </button>
                ))}
              </div>
            </div>

            {isStale && (
              <div className="flex items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
                <AlertTriangle className="h-4 w-4 shrink-0" />
                Market quote is stale or awaiting live MT5 worker stream. New
                orders are blocked while data is stale.
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <p className="text-xs text-slate-400">Bid</p>
                <p className="mt-1 text-2xl font-mono font-bold text-emerald-400">
                  {activeQuote?.bid ?? "—"}
                </p>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <p className="text-xs text-slate-400">Ask</p>
                <p className="mt-1 text-2xl font-mono font-bold text-rose-400">
                  {activeQuote?.ask ?? "—"}
                </p>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <p className="text-xs text-slate-400">Spread</p>
                <p className="mt-1 text-2xl font-mono font-bold text-amber-300">
                  {activeQuote?.spread ?? "—"}
                </p>
              </div>
            </div>

            <CandlestickChart candles={candlesQuery.data?.candles ?? []} />
          </div>
        );
      }}
    </AppShell>
  );
}
