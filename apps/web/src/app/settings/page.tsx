"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Trash2, Plus, RotateCcw } from "lucide-react";
import { AppShell } from "@/components/AppShell";

interface TradingSettings {
  id: string;
  symbol: string;
  riskPercent: string;
  dailyLossLimit: string;
  weeklyLossLimit: string;
  maxSpread: string;
  maxDeviationPoints: number;
  maxDailyTrades?: number;
  maxPositions?: number;
  commissionPerLot: string;
  approvalExpirySeconds: number;
  postRejectionCooldownMinutes: number;
  aiFallbackMode: "DETERMINISTIC_ONLY" | "SKIP";
  demoAutoExecute?: boolean;
  sessionWindows?: Record<string, unknown>;
}

type InstrumentKey = "GOLD" | "CRYPTO";
type SessionKey = "ASIAN" | "LONDON" | "LONDON_NY_OVERLAP" | "NEW_YORK" | "ALL";
interface InstrumentControl {
  enabled: boolean;
  sessions: SessionKey[];
}
type InstrumentControls = Record<InstrumentKey, InstrumentControl>;

const INSTRUMENTS: { key: InstrumentKey; label: string }[] = [
  { key: "GOLD", label: "Gold (XAUUSD)" },
  { key: "CRYPTO", label: "Bitcoin (BTCUSD)" },
];
const SESSIONS: { key: SessionKey; label: string }[] = [
  // Bangladesh time (UTC+6); the worker's hours are Asian 00–08, London 07–16,
  // overlap 12–16 and New York 12–21 UTC
  { key: "ASIAN", label: "Asian 06:00–14:00" },
  { key: "LONDON", label: "London 13:00–22:00" },
  { key: "LONDON_NY_OVERLAP", label: "London/NY overlap 18:00–22:00" },
  { key: "NEW_YORK", label: "New York 18:00–03:00" },
  { key: "ALL", label: "24 hours" },
];
// The worker's built-in defaults, used until the owner saves their own choice
const DEFAULT_CONTROLS: InstrumentControls = {
  GOLD: { enabled: true, sessions: ["LONDON", "NEW_YORK"] },
  CRYPTO: { enabled: true, sessions: ["ALL"] },
};

function controlsFromSettings(s: TradingSettings): InstrumentControls {
  const saved = (s.sessionWindows?.instruments ?? {}) as Partial<InstrumentControls>;
  const out = { ...DEFAULT_CONTROLS };
  for (const { key } of INSTRUMENTS) {
    const entry = saved[key];
    if (entry && typeof entry.enabled === "boolean" && Array.isArray(entry.sessions)) {
      out[key] = { enabled: entry.enabled, sessions: entry.sessions };
    }
  }
  return out;
}

interface StrategyItem {
  id: string;
  name: string;
  version: string;
  timeframe: string;
  isActive: boolean;
  parameters?: Record<string, unknown>;
}

// Strategies that read the M15 ADX sideways filter (`m15AdxMin`, 0 = off)
const ADX_FILTER_STRATEGIES = new Set(["Ema-20-Low-High"]);
const DEFAULT_ADX_MIN = 15;

const STRATEGY_NOTES: Record<string, string> = {
  "Ema-Smart-Strategy":
    "H4 + H1 trend, M15 pullback and liquidity sweep, M5 structure break. Risks 0.25% per trade with TP at 2R, at most 3 trades a day per instrument. Goes first when both strategies signal together.",
  "Ema-20-Low-High":
    "Breakout of the EMA20 high/low channel with the M15 trend (Gold on M15, Bitcoin on M5). Uses the risk settings above.",
};

function adxMinOf(st: StrategyItem): number {
  const raw = Number(st.parameters?.m15AdxMin ?? 0);
  return Number.isFinite(raw) && raw > 0 ? raw : 0;
}

interface BlackoutItem {
  id: string;
  title: string;
  reason: string | null;
  startsAt: string;
  endsAt: string;
  isActive: boolean;
}

export default function SettingsPage() {
  const queryClient = useQueryClient();
  const [msg, setMsg] = useState<string | null>(null);
  const [resetNote, setResetNote] = useState("");
  const [boTitle, setBoTitle] = useState("");
  const [boStart, setBoStart] = useState("");
  const [boEnd, setBoEnd] = useState("");
  const [riskPatch, setRiskPatch] = useState<Partial<TradingSettings>>({});
  const [instDraft, setInstDraft] = useState<InstrumentControls | null>(null);
  const [instSaving, setInstSaving] = useState(false);
  // Shown beside the instruments Save button: the page-top message is off screen there
  const [instMsg, setInstMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [adxDraft, setAdxDraft] = useState<Record<string, string>>({});

  const settingsQuery = useQuery<{ settings: TradingSettings | null }>({
    queryKey: ["settings"],
    queryFn: async () => {
      const res = await fetch("/api/v1/settings/trading", {
        credentials: "include",
      });
      if (!res.ok) throw new Error("Failed");
      return res.json() as Promise<{ settings: TradingSettings | null }>;
    },
    retry: false,
  });

  const strategiesQuery = useQuery<{ strategies: StrategyItem[] }>({
    queryKey: ["strategies"],
    queryFn: async () => {
      const res = await fetch("/api/v1/strategies", { credentials: "include" });
      if (!res.ok) throw new Error("Failed");
      return res.json() as Promise<{ strategies: StrategyItem[] }>;
    },
    retry: false,
  });

  const blackoutsQuery = useQuery<{ blackouts: BlackoutItem[] }>({
    queryKey: ["blackouts"],
    queryFn: async () => {
      const res = await fetch("/api/v1/blackouts", { credentials: "include" });
      if (!res.ok) throw new Error("Failed");
      return res.json() as Promise<{ blackouts: BlackoutItem[] }>;
    },
    retry: false,
  });

  const saveSettings = async (csrfToken: string | null) => {
    if (!csrfToken || Object.keys(riskPatch).length === 0) return;
    setMsg(null);
    const res = await fetch("/api/v1/settings/trading", {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "x-csrf-token": csrfToken,
      },
      credentials: "include",
      body: JSON.stringify(riskPatch),
    });
    const data = (await res.json().catch(() => ({}))) as { error?: string };
    if (!res.ok) {
      setMsg(data.error ?? "Failed to save settings");
    } else {
      setMsg("Trading settings saved & audited.");
      setRiskPatch({});
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
    }
  };

  const saveInstruments = async (csrfToken: string | null) => {
    if (!csrfToken || !instDraft || instSaving) return;
    // No session picked means "do not trade it": save the instrument as OFF
    const instruments = { ...instDraft };
    for (const { key } of INSTRUMENTS) {
      if (instruments[key].sessions.length === 0) {
        instruments[key] = { ...instruments[key], enabled: false };
      }
    }
    setInstMsg(null);
    setInstSaving(true);
    try {
      const res = await fetch("/api/v1/settings/trading", {
        method: "PATCH",
        headers: {
          "Content-Type": "application/json",
          "x-csrf-token": csrfToken,
        },
        credentials: "include",
        body: JSON.stringify({ instruments }),
      });
      const data = (await res.json().catch(() => ({}))) as { error?: string };
      if (!res.ok) {
        setInstMsg({
          ok: false,
          text: data.error ?? "Failed to save instruments & sessions",
        });
        return;
      }
      // Load the saved values before dropping the draft, so the old ones never flash back
      await queryClient.invalidateQueries({ queryKey: ["settings"] });
      setInstDraft(null);
      setInstMsg({ ok: true, text: "Instruments & sessions saved & audited." });
    } catch {
      setInstMsg({ ok: false, text: "Could not reach the server. Not saved." });
    } finally {
      setInstSaving(false);
    }
  };

  const resetWeekly = async (csrfToken: string | null) => {
    if (!csrfToken) return;
    setMsg(null);
    const res = await fetch("/api/v1/risk/weekly/reset", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "x-csrf-token": csrfToken,
      },
      credentials: "include",
      body: JSON.stringify({ note: resetNote }),
    });
    const data = (await res.json().catch(() => ({}))) as { error?: string };
    setMsg(
      res.ok
        ? "Weekly loss limit reset and logged to Audit Log."
        : (data.error ?? "Weekly reset failed"),
    );
    if (res.ok) {
      setResetNote("");
      void queryClient.invalidateQueries({ queryKey: ["dashboard-summary"] });
    }
  };

  const toggleStrategy = async (s: StrategyItem, csrfToken: string | null) => {
    if (!csrfToken) return;
    setMsg(null);
    const res = await fetch(`/api/v1/strategies/${s.id}`, {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "x-csrf-token": csrfToken,
      },
      credentials: "include",
      body: JSON.stringify({ isActive: !s.isActive }),
    });
    setMsg(
      res.ok
        ? `${s.name} is now ${s.isActive ? "OFF" : "ON"}.`
        : `Could not switch ${s.name}. Please try again.`,
    );
    void queryClient.invalidateQueries({ queryKey: ["strategies"] });
  };

  const saveAdxFilter = async (
    s: StrategyItem,
    value: number,
    csrfToken: string | null,
  ) => {
    if (!csrfToken) return;
    if (!Number.isFinite(value) || value < 0 || value > 50) {
      setMsg("ADX level must be between 1 and 50 (0 switches the filter off).");
      return;
    }
    setMsg(null);
    const res = await fetch(`/api/v1/strategies/${s.id}`, {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "x-csrf-token": csrfToken,
      },
      credentials: "include",
      body: JSON.stringify({ parameters: { m15AdxMin: value } }),
    });
    const data = (await res.json().catch(() => ({}))) as { error?: string };
    if (!res.ok) {
      setMsg(data.error ?? "Failed to update the ADX filter");
    } else {
      setMsg(
        value > 0
          ? `${s.name}: sideways filter ON (no entry while M15 ADX < ${value}).`
          : `${s.name}: sideways filter OFF.`,
      );
      setAdxDraft((d) => {
        const next = { ...d };
        delete next[s.id];
        return next;
      });
      void queryClient.invalidateQueries({ queryKey: ["strategies"] });
    }
  };

  const addBlackout = async (csrfToken: string | null) => {
    if (!csrfToken || !boTitle || !boStart || !boEnd) return;
    setMsg(null);
    const res = await fetch("/api/v1/blackouts", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "x-csrf-token": csrfToken,
      },
      credentials: "include",
      body: JSON.stringify({
        title: boTitle,
        startsAt: new Date(boStart).toISOString(),
        endsAt: new Date(boEnd).toISOString(),
      }),
    });
    const data = (await res.json().catch(() => ({}))) as { error?: string };
    if (!res.ok) {
      setMsg(data.error ?? "Failed to create blackout window");
    } else {
      setBoTitle("");
      setBoStart("");
      setBoEnd("");
      setMsg("Blackout window created.");
      void queryClient.invalidateQueries({ queryKey: ["blackouts"] });
    }
  };

  const deleteBlackout = async (id: string, csrfToken: string | null) => {
    if (!csrfToken) return;
    await fetch(`/api/v1/blackouts/${id}`, {
      method: "DELETE",
      headers: { "x-csrf-token": csrfToken },
      credentials: "include",
    });
    void queryClient.invalidateQueries({ queryKey: ["blackouts"] });
  };

  const toggleDemoAutoExecute = async (
    nextValue: boolean,
    csrfToken: string | null,
  ) => {
    if (!csrfToken) return;
    setMsg(null);
    const res = await fetch("/api/v1/settings/trading", {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "x-csrf-token": csrfToken,
      },
      credentials: "include",
      body: JSON.stringify({ demoAutoExecute: nextValue }),
    });
    const data = (await res.json().catch(() => ({}))) as { error?: string };
    if (!res.ok) {
      setMsg(data.error ?? "Failed to update Demo Auto-Execute");
    } else {
      setMsg(
        nextValue
          ? "Demo Auto-Execute ENABLED (DEMO ONLY — Real/LIVE accounts remain strictly manual)."
          : "Demo Auto-Execute DISABLED (Manual approval required for all trades).",
      );
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
      void queryClient.invalidateQueries({ queryKey: ["dashboard-summary"] });
    }
  };

  return (
    <AppShell>
      {({ csrfToken, accountMode }) => {
        const s = settingsQuery.data?.settings;
        const isLive = accountMode === "LIVE";
        const autoDemoOn = !isLive && Boolean(s?.demoAutoExecute);
        return (
          <div className="mx-auto max-w-5xl px-6 py-8 space-y-8">
            <div>
              <h1 className="text-2xl font-bold">
                Risk, Strategy &amp; Blackout Settings
              </h1>
              <p className="text-xs text-slate-400">
                Strict v1 safety bounds enforced server-side (risk ≤ 2.00%, max
                positions = 1, mandatory SL)
              </p>
            </div>

            {msg && (
              <div className="rounded-lg border border-slate-700 bg-slate-900 px-4 py-2 text-xs text-slate-200">
                {msg}
              </div>
            )}

            {s && (
              <section className="rounded-xl border border-violet-500/30 bg-violet-950/20 p-5 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-4">
                  <div className="space-y-1">
                    <div className="flex items-center gap-2">
                      <h2 className="text-sm font-semibold text-white">
                        Demo Auto-Execute (DEMO ONLY)
                      </h2>
                      <span
                        className={`rounded px-2 py-0.5 text-[11px] font-semibold border ${
                          isLive
                            ? "bg-rose-500/20 text-rose-300 border-rose-500/40"
                            : autoDemoOn
                              ? "bg-violet-500/25 text-violet-200 border-violet-400/50"
                              : "bg-slate-800 text-slate-300 border-slate-700"
                        }`}
                      >
                        {isLive
                          ? "LOCKED OFF (LIVE)"
                          : autoDemoOn
                            ? "AUTO DEMO ON"
                            : "MANUAL APPROVAL"}
                      </span>
                    </div>
                    <p className="text-xs text-slate-300 max-w-2xl">
                      When enabled on a <strong>DEMO</strong> account, valid SMC
                      scalper setups (M15/M5 analysis, M3 entry) are automatically approved and executed
                      with mandatory Stop Loss, Take Profit, and full risk
                      validation. <strong>LIVE accounts are hard-locked</strong>{" "}
                      to manual human approval and automatically disable this
                      option.
                    </p>
                  </div>
                  <button
                    type="button"
                    disabled={!csrfToken || isLive}
                    onClick={() =>
                      void toggleDemoAutoExecute(!s.demoAutoExecute, csrfToken)
                    }
                    className={`rounded-md px-4 py-2 text-xs font-semibold transition disabled:opacity-40 ${
                      autoDemoOn
                        ? "bg-rose-500/20 text-rose-200 border border-rose-500/40 hover:bg-rose-500/30"
                        : "bg-violet-500 text-white hover:bg-violet-400"
                    }`}
                  >
                    {isLive
                      ? "Disabled on LIVE"
                      : autoDemoOn
                        ? "Turn OFF (Require Approval)"
                        : "Turn ON (Auto-Trade DEMO)"}
                  </button>
                </div>
              </section>
            )}

            {s && (
              <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-4">
                <h2 className="text-sm font-semibold">Risk Parameters</h2>
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 text-xs">
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Risk % per trade (0.05 – 2.00)
                    </span>
                    <input
                      defaultValue={s.riskPercent}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          riskPercent: e.target.value,
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">Max Spread</span>
                    <input
                      defaultValue={s.maxSpread}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          maxSpread: e.target.value,
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Commission / Lot (account currency)
                    </span>
                    <input
                      defaultValue={s.commissionPerLot}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          commissionPerLot: e.target.value,
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Max Trades / Day (1 – 100)
                    </span>
                    <input
                      type="number"
                      min={1}
                      max={100}
                      defaultValue={s.maxDailyTrades ?? 5}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          maxDailyTrades: Number(e.target.value),
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Max Open Positions (1 – 3, one per symbol)
                    </span>
                    <input
                      type="number"
                      min={1}
                      max={3}
                      defaultValue={s.maxPositions ?? 1}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          maxPositions: Number(e.target.value),
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Daily Loss Limit % (0.25 – 10.00)
                    </span>
                    <input
                      defaultValue={s.dailyLossLimit}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          dailyLossLimit: e.target.value,
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Weekly Loss Limit % (0.50 – 20.00)
                    </span>
                    <input
                      defaultValue={s.weeklyLossLimit}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          weeklyLossLimit: e.target.value,
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Max Deviation (points)
                    </span>
                    <input
                      type="number"
                      defaultValue={s.maxDeviationPoints}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          maxDeviationPoints: Number(e.target.value),
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">
                      Approval Expiry (seconds)
                    </span>
                    <input
                      type="number"
                      defaultValue={s.approvalExpirySeconds}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          approvalExpirySeconds: Number(e.target.value),
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-slate-400">AI Fallback Mode</span>
                    <select
                      defaultValue={s.aiFallbackMode}
                      onChange={(e) =>
                        setRiskPatch((p) => ({
                          ...p,
                          aiFallbackMode: e.target.value as
                            | "DETERMINISTIC_ONLY"
                            | "SKIP",
                        }))
                      }
                      className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-1.5"
                    >
                      <option value="DETERMINISTIC_ONLY">
                        DETERMINISTIC_ONLY
                      </option>
                      <option value="SKIP">SKIP</option>
                    </select>
                  </label>
                </div>
                <button
                  type="button"
                  disabled={!csrfToken}
                  onClick={() => void saveSettings(csrfToken)}
                  className="rounded-md bg-amber-500 px-4 py-1.5 text-xs font-semibold text-slate-950 hover:bg-amber-400 disabled:opacity-40"
                >
                  Save Settings
                </button>
              </section>
            )}

            {s && (() => {
              const controls = instDraft ?? controlsFromSettings(s);
              const update = (key: InstrumentKey, next: InstrumentControl) => {
                if (instSaving) return;
                setInstMsg(null);
                setInstDraft({ ...controls, [key]: next });
              };
              const toggleSession = (key: InstrumentKey, session: SessionKey) => {
                const current = controls[key];
                const has = current.sessions.includes(session);
                let sessions: SessionKey[];
                if (session === "ALL") {
                  sessions = has ? [] : ["ALL"];
                } else {
                  const named = current.sessions.filter((x) => x !== "ALL");
                  sessions = has
                    ? named.filter((x) => x !== session)
                    : [...named, session];
                }
                update(key, { ...current, sessions });
              };
              return (
                <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-4">
                  <div className="space-y-1">
                    <h2 className="text-sm font-semibold">
                      Instruments &amp; Sessions (BD time)
                    </h2>
                    <p className="text-xs text-slate-400 max-w-3xl">
                      Choose which instruments the bot opens new trades on, and in
                      which sessions: this is the only place that sets the trading
                      hours. Switching one OFF stops new entries only: open
                      positions keep their SL / TP and exits. Gold never
                      trades on weekends or in the 03:00–04:00 rollover.
                    </p>
                  </div>
                  <div className="space-y-2">
                    {INSTRUMENTS.map(({ key, label }) => {
                      const c = controls[key];
                      return (
                        <div
                          key={key}
                          className="flex flex-wrap items-center gap-4 rounded-lg border border-slate-800 bg-slate-950/60 px-4 py-2.5 text-xs"
                        >
                          <span className="w-36 font-semibold">{label}</span>
                          <button
                            type="button"
                            onClick={() => update(key, { ...c, enabled: !c.enabled })}
                            className={`w-16 rounded px-3 py-1 font-semibold ${
                              c.enabled
                                ? "bg-emerald-500/20 text-emerald-300"
                                : "bg-slate-800 text-slate-400"
                            }`}
                          >
                            {c.enabled ? "ON" : "OFF"}
                          </button>
                          <div
                            className={`flex flex-wrap gap-3 ${c.enabled ? "" : "opacity-40"}`}
                          >
                            {SESSIONS.map(({ key: sk, label: sl }) => (
                              <label
                                key={sk}
                                className="inline-flex items-center gap-1.5"
                              >
                                <input
                                  type="checkbox"
                                  disabled={!c.enabled}
                                  checked={c.sessions.includes(sk)}
                                  onChange={() => toggleSession(key, sk)}
                                />
                                <span className="text-slate-300">{sl}</span>
                              </label>
                            ))}
                          </div>
                          {c.enabled && c.sessions.length === 0 && (
                            <span className="text-amber-300">
                              No session picked: will be saved as OFF
                            </span>
                          )}
                        </div>
                      );
                    })}
                  </div>
                  <div className="flex flex-wrap items-center gap-3">
                    <button
                      type="button"
                      disabled={!csrfToken || !instDraft || instSaving}
                      onClick={() => void saveInstruments(csrfToken)}
                      className="rounded-md bg-amber-500 px-4 py-1.5 text-xs font-semibold text-slate-950 hover:bg-amber-400 disabled:opacity-40"
                    >
                      {instSaving ? "Saving..." : <>Save Instruments &amp; Sessions</>}
                    </button>
                    {instMsg && (
                      <span
                        role="status"
                        className={`text-xs ${instMsg.ok ? "text-emerald-300" : "text-rose-300"}`}
                      >
                        {instMsg.text}
                      </span>
                    )}
                  </div>
                </section>
              );
            })()}

            <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-3">
              <h2 className="text-sm font-semibold">
                Weekly Loss Limit Manual Review &amp; Reset
              </h2>
              <p className="text-xs text-slate-400">
                If the weekly loss limit trips, enter a review note (min 10
                characters) to audit and reset. The reset works once the loss is
                back under the limit; otherwise the lock ends with the week
                (Monday 06:00 AM BD time).
              </p>
              <div className="flex flex-wrap gap-2">
                <input
                  value={resetNote}
                  onChange={(e) => setResetNote(e.target.value)}
                  placeholder="Document review findings before resetting weekly lock..."
                  className="flex-1 min-w-[260px] rounded border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs"
                />
                <button
                  type="button"
                  disabled={!csrfToken || resetNote.trim().length < 10}
                  onClick={() => void resetWeekly(csrfToken)}
                  className="inline-flex items-center gap-1.5 rounded-md border border-amber-500/50 bg-amber-500/15 px-3 py-1.5 text-xs font-semibold text-amber-200 disabled:opacity-40"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  Reset Weekly Lock
                </button>
              </div>
            </section>

            <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-3">
              <div>
                <h2 className="text-sm font-semibold">Strategies</h2>
                <p className="text-xs text-slate-400">
                  Switch each strategy on or off. OFF stops new trades only; open trades
                  are still managed to their exit.
                </p>
              </div>
              <div className="space-y-2">
                {(strategiesQuery.data?.strategies ?? []).map((st) => {
                  const adxMin = adxMinOf(st);
                  const adxOn = adxMin > 0;
                  const adxText = adxDraft[st.id] ?? String(adxOn ? adxMin : DEFAULT_ADX_MIN);
                  const adxValue = Number(adxText);
                  return (
                    <div
                      key={st.id}
                      className="rounded-lg border border-slate-800 bg-slate-950/60 px-4 py-2.5 text-xs space-y-2"
                    >
                      <div className="flex items-center justify-between gap-4">
                        <div>
                          <span className="font-semibold">
                            {st.name} v{st.version}
                          </span>{" "}
                          <span className="text-slate-400">({st.timeframe})</span>
                          {STRATEGY_NOTES[st.name] && (
                            <p className="mt-1 text-slate-400">{STRATEGY_NOTES[st.name]}</p>
                          )}
                        </div>
                        <button
                          type="button"
                          disabled={!csrfToken}
                          role="switch"
                          aria-checked={st.isActive}
                          aria-label={st.name}
                          onClick={() => void toggleStrategy(st, csrfToken)}
                          className={`w-16 shrink-0 rounded px-3 py-1 font-semibold ${
                            st.isActive
                              ? "bg-emerald-500/20 text-emerald-300"
                              : "bg-slate-800 text-slate-400"
                          }`}
                        >
                          {st.isActive ? "ON" : "OFF"}
                        </button>
                      </div>
                      {ADX_FILTER_STRATEGIES.has(st.name) && (
                        <div className="flex flex-wrap items-center gap-3 border-t border-slate-800 pt-2">
                          <span className="text-slate-300">
                            Sideways filter (M15 ADX)
                          </span>
                          <button
                            type="button"
                            disabled={!csrfToken}
                            onClick={() =>
                              void saveAdxFilter(
                                st,
                                adxOn ? 0 : adxValue > 0 ? adxValue : DEFAULT_ADX_MIN,
                                csrfToken,
                              )
                            }
                            className={`w-16 rounded px-3 py-1 font-semibold ${
                              adxOn
                                ? "bg-emerald-500/20 text-emerald-300"
                                : "bg-slate-800 text-slate-400"
                            }`}
                          >
                            {adxOn ? "ON" : "OFF"}
                          </button>
                          <label className="inline-flex items-center gap-1.5 text-slate-400">
                            No entry while ADX &lt;
                            <input
                              type="number"
                              min={1}
                              max={50}
                              value={adxText}
                              onChange={(e) =>
                                setAdxDraft((d) => ({ ...d, [st.id]: e.target.value }))
                              }
                              className="w-16 rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                            />
                          </label>
                          {adxOn && adxDraft[st.id] !== undefined && adxValue !== adxMin && (
                            <button
                              type="button"
                              disabled={!csrfToken || !(adxValue > 0)}
                              onClick={() => void saveAdxFilter(st, adxValue, csrfToken)}
                              className="rounded-md bg-amber-500 px-3 py-1 font-semibold text-slate-950 hover:bg-amber-400 disabled:opacity-40"
                            >
                              Save level
                            </button>
                          )}
                          <span className="text-slate-500">
                            Backtest: 15 worked best; 20+ cut good breakouts.
                          </span>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </section>

            <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-4">
              <h2 className="text-sm font-semibold">
                News Blackout Windows (UTC / Local)
              </h2>
              <div className="grid grid-cols-1 sm:grid-cols-4 gap-2 text-xs">
                <input
                  value={boTitle}
                  onChange={(e) => setBoTitle(e.target.value)}
                  placeholder="Event title (e.g. US NFP)"
                  className="rounded border border-slate-700 bg-slate-950 px-3 py-1.5"
                />
                <input
                  type="datetime-local"
                  value={boStart}
                  onChange={(e) => setBoStart(e.target.value)}
                  className="rounded border border-slate-700 bg-slate-950 px-3 py-1.5"
                />
                <input
                  type="datetime-local"
                  value={boEnd}
                  onChange={(e) => setBoEnd(e.target.value)}
                  className="rounded border border-slate-700 bg-slate-950 px-3 py-1.5"
                />
                <button
                  type="button"
                  disabled={!csrfToken || !boTitle || !boStart || !boEnd}
                  onClick={() => void addBlackout(csrfToken)}
                  className="inline-flex items-center justify-center gap-1 rounded bg-sky-500 px-3 py-1.5 font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-40"
                >
                  <Plus className="h-3.5 w-3.5" />
                  Add Window
                </button>
              </div>

              <div className="space-y-2">
                {(blackoutsQuery.data?.blackouts ?? []).map((b) => (
                  <div
                    key={b.id}
                    className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-4 py-2 text-xs"
                  >
                    <div>
                      <span className="font-semibold">{b.title}</span>
                      <span className="ml-3 font-mono text-slate-400">
                        {b.startsAt.slice(0, 16)} → {b.endsAt.slice(0, 16)} UTC
                      </span>
                    </div>
                    <button
                      type="button"
                      disabled={!csrfToken}
                      onClick={() => void deleteBlackout(b.id, csrfToken)}
                      className="text-rose-400 hover:text-rose-300"
                      aria-label="Delete blackout"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  </div>
                ))}
              </div>
            </section>
          </div>
        );
      }}
    </AppShell>
  );
}
