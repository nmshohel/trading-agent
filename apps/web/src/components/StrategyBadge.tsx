/** Which strategy opened a trade; each one keeps its own colour on every page. */
const COLORS: Record<string, string> = {
  "Ema-Smart-Strategy": "bg-violet-500/15 text-violet-300",
  "Ema-20-Low-High": "bg-sky-500/15 text-sky-300",
};

export function StrategyBadge({ name }: { name?: string | null }) {
  if (!name) {
    return (
      <span className="text-slate-500" title="Not opened by the agent, or its strategy is not recorded">
        —
      </span>
    );
  }
  return (
    <span
      className={`whitespace-nowrap rounded px-2 py-0.5 font-semibold ${
        COLORS[name] ?? "bg-slate-800 text-slate-300"
      }`}
    >
      {name}
    </span>
  );
}
