"""Backtest of Ema-Smart-Strategy variants A-D next to the existing Ema-20-Low-High (0).

    0  Ema-20-Low-High as it trades today (Gold M15, Bitcoin M5, band-close exit)
    A  H4/H1 trend + M15 pullback + first M5 close beyond the band
    B  A + M15 liquidity sweep
    C  B + M5 BOS / CHoCH
    D  C + ADX and ATR filters = the full strategy

Signals come from `app.strategy.ema_smart_rules`, the code the worker runs. Fills and
exits are simulated on M1 candles (M5 where the broker has no M1; bid prices): market
orders fill at the first open after the signal with the candle's spread plus slippage; the
stop is checked before the target; swap is charged per rollover. Results are in R (1R =
the risk of the trade).

    python -m backtest.ema_smart_backtest --save-dir DIR     # read history from MT5
    python -m backtest.ema_smart_backtest --data-dir DIR     # reuse saved history
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from app.market.features import (
    is_in_allowed_session,
    is_in_rollover_break,
    is_weekend_market_closed,
)
from app.market.instruments import resolve_instrument_profile
from app.strategy.ema_smart_rules import (
    Frame,
    Prepared,
    SmartParams,
    Timeframe,
    beyond_band,
    ema,
    find_setups,
    last_closed,
    prepare,
    pulled_back,
    trend,
)

TIMEFRAMES = {"M1": 1, "M5": 5, "M15": 15, "H1": 16385, "H4": 16388}
TYPICAL_SPREAD = {"GOLD": 0.20, "CRYPTO": 6.4}
MAX_SPREAD = {"GOLD": 0.60, "CRYPTO": 35.0}
FRIDAY_CLOSE = (20, 30)
DAY = 86400


@dataclass(frozen=True)
class Specs:
    point: float
    swap_long: float  # points per night (swap mode 1)
    swap_short: float
    triple_day: int  # Python weekday charged three nights


@dataclass(frozen=True)
class Signal:
    time: int  # close time of the signal candle
    side: int
    close: float
    stop_base: float
    key: int  # one trade per key
    info: dict[str, Any]


@dataclass(frozen=True)
class Trade:
    symbol: str
    side: int
    opened: int
    closed: int
    r: float
    cost_r: float  # spread + slippage + swap, in R
    reason: str
    risk: float  # price distance entry -> stop
    info: dict[str, Any]


@dataclass
class Market:
    symbol: str
    specs: Specs
    m1: Any
    frames: dict[str, Frame]
    sessions: tuple[str, ...]

    def __post_init__(self) -> None:
        self.asset = resolve_instrument_profile(self.symbol).asset_class
        self.gold = self.asset == "GOLD"
        self.t1 = self.m1["time"].astype(np.int64)
        self.spread1 = np.maximum(
            self.m1["spread"] * self.specs.point, TYPICAL_SPREAD[self.asset]
        )

    def open_for_entry(self, at: int) -> bool:
        now = datetime.fromtimestamp(at, UTC)
        if not is_in_allowed_session(now, list(self.sessions)):
            return False
        if not self.gold:
            return True
        return not (is_weekend_market_closed(now) or is_in_rollover_break(now))


def _friday_close(at: int) -> int:
    """Epoch of the first Friday 20:30 UTC at or after `at`."""
    day = at - at % DAY
    weekday = datetime.fromtimestamp(at, UTC).weekday()
    cut = day + ((4 - weekday) % 7) * DAY + FRIDAY_CLOSE[0] * 3600 + FRIDAY_CLOSE[1] * 60
    return cut if cut >= at else cut + 7 * DAY


def _nights(start: int, end: int, triple_day: int) -> int:
    """21:00 UTC weekday rollovers crossed; the broker's triple day counts three."""
    total, t = 0, start - (start - 21 * 3600) % DAY + DAY
    while t <= end:
        wd = datetime.fromtimestamp(t, UTC).weekday()
        total += 0 if wd >= 5 else 3 if wd == triple_day else 1
        t += DAY
    return total


def simulate(
    mk: Market,
    signals: list[Signal],
    *,
    target_r: float | None = 2.0,
    slippage: float = 0.5,
    max_per_day: int | None = 3,
    exit_bars: tuple[Frame, Any, Any] | None = None,
    log: Counter[str] | None = None,
) -> list[Trade]:
    """Trade `signals` one at a time. `exit_bars` = (frame, upper, lower) closes on a
    band close (variant 0) instead of a target."""
    m1, t1, sp = mk.m1, mk.t1, mk.spread1
    o, h, lo = m1["open"], m1["high"], m1["low"]
    done: set[int] = set()
    per_day: Counter[int] = Counter()
    out: list[Trade] = []
    busy_until = 0
    log = log if log is not None else Counter()
    for s in sorted(signals, key=lambda x: x.time):
        if s.key in done:
            continue
        if not mk.open_for_entry(s.time):
            log["outside session"] += 1
            continue
        i = int(np.searchsorted(t1, s.time))
        if i >= len(t1) or t1[i] - s.time > 240:
            log["no price"] += 1
            continue
        if target_r is not None and mk.gold and _friday_close(s.time) - s.time < 60:
            continue
        spread = float(sp[i])
        entry = s.close + spread if s.side == 1 else s.close
        stop = s.stop_base if s.side == 1 else s.stop_base + spread
        risk = (entry - stop) * s.side
        if risk <= 0 or spread > MAX_SPREAD[mk.asset] or spread > 0.25 * risk:
            log["spread"] += 1
            continue
        done.add(s.key)
        if s.time < busy_until:
            log["blocked: position open"] += 1
            continue
        day = s.time // DAY
        if max_per_day is not None and per_day[day] >= max_per_day:
            log["blocked: daily trades"] += 1
            continue
        target = entry + s.side * risk * target_r if target_r is not None else None
        live = float(o[i]) + (spread if s.side == 1 else 0.0)
        live_risk = (live - stop) * s.side
        if live_risk <= 0 or (
            target is not None and (target - live) * s.side < 1.8 * live_risk
        ):
            log["blocked: price moved"] += 1
            continue
        slip = slippage * spread
        fill = live + s.side * slip
        per_day[day] += 1

        # Exit times that do not depend on price
        limit, why = int(t1[-1]) + 60, "END"
        if target_r is not None and mk.gold:
            limit, why = _friday_close(s.time), "WEEKEND_CLOSE"
        if exit_bars is not None:
            fr, up, dn = exit_bars
            a = int(np.searchsorted(fr.end, t1[i], side="right"))
            hit = fr.close[a:] < dn[a:] if s.side == 1 else fr.close[a:] > up[a:]
            if hit.any():
                limit, why = int(fr.end[a + int(np.argmax(hit))]), "RULE"
        stop_at = int(np.searchsorted(t1, limit))
        x, reason, j = None, why, i
        while j < stop_at and x is None:
            e = min(j + 3000, stop_at)
            if s.side == 1:
                sl = lo[j:e] <= stop
                tp = h[j:e] >= target if target is not None else np.zeros(e - j, bool)
            else:
                sl = h[j:e] + sp[j:e] >= stop
                tp = lo[j:e] + sp[j:e] <= target if target is not None else np.zeros(e - j, bool)
            any_hit = sl | tp
            if any_hit.any():
                q = j + int(np.argmax(any_hit))
                if sl[q - j]:
                    gap = float(o[q]) + (0.0 if s.side == 1 else float(sp[q]))
                    x = (min(stop, gap) if s.side == 1 else max(stop, gap)) - s.side * slip
                    reason = "SL"
                else:
                    x, reason = float(target or 0.0), "TP"
                closed = int(t1[q]) + 60
            j = e
        if x is None:
            if stop_at >= len(t1):
                log["still open"] += 1
                break
            x = float(o[stop_at]) + (0.0 if s.side == 1 else float(sp[stop_at])) - s.side * slip
            closed = int(t1[stop_at])
        nights = _nights(int(t1[i]), closed, mk.specs.triple_day)
        rate = mk.specs.swap_long if s.side == 1 else mk.specs.swap_short
        swap = nights * rate * mk.specs.point
        r = ((x - fill) * s.side + swap) / live_risk
        cost = (spread + slip * (1 if reason == "TP" else 2) - swap) / live_risk
        busy_until = closed
        out.append(
            Trade(mk.symbol, s.side, s.time, closed, r, cost, reason, live_risk, s.info)
        )
    return out


def signals_a(d: Prepared) -> list[Signal]:
    p, out = d.p, []
    for m in range(1, len(d.m5)):
        side = int(d.trend_at_m5[m])
        k = int(d.m15_of_m5[m])
        if side == 0 or k < 250 or not beyond_band(d, side, m) or beyond_band(d, side, m - 1):  # type: ignore[arg-type]
            continue
        if not pulled_back(d, side, k):  # type: ignore[arg-type]
            continue
        w = slice(k - p.pullback_max_age + 1, k + 1)
        ext = d.m15.low[w].min() if side == 1 else d.m15.high[w].max()
        atr = float(d.atr15[k])
        stop = float(ext) - side * p.stop_buffer_atr * atr
        dist = (d.m5.close[m] - stop) * side
        if 0 < dist <= p.max_stop_atr * atr:
            t = int(d.m5.end[m])
            out.append(Signal(t, side, float(d.m5.close[m]), stop, t, {}))
    return out


def signals_setups(d: Prepared, funnel: dict[str, int] | None = None) -> list[Signal]:
    return [
        Signal(e.close_time, s.side, e.close, e.stop_base, s.sweep_time * s.side, e.evidence)
        for s in find_setups(d, funnel)
        for e in s.entries
    ]


def signals_existing(mk: Market) -> tuple[list[Signal], tuple[Frame, Any, Any]]:
    """Ema-20-Low-High: first close beyond the band with the strict M15 trend."""
    from app.market.indicators import compute_atr

    f = mk.frames["M15" if mk.gold else "M5"]
    up, dn = ema(f.high, 20), ema(f.low, 20)
    import pandas as pd

    atr = compute_atr(pd.Series(f.high), pd.Series(f.low), pd.Series(f.close), 14).to_numpy()
    m15 = mk.frames["M15"]
    tr = trend(m15, SmartParams())[last_closed(m15, f.end)]
    c, out = f.close, []
    for i in range(300, len(f)):
        side = 1 if c[i] > up[i] and c[i - 1] <= up[i - 1] else 0
        side = -1 if c[i] < dn[i] and c[i - 1] >= dn[i - 1] else side
        if side == 0 or tr[i] != side:
            continue
        stop = min(dn[i] - atr[i], c[i] - 1.5 * atr[i]) if side == 1 else max(
            up[i] + atr[i], c[i] + 1.5 * atr[i]
        )
        t = int(f.end[i])
        out.append(Signal(t, side, float(c[i]), float(stop), t, {}))
    return out, (f, up, dn)


def run_variant(
    mk: Market, name: str, p: SmartParams, *, slippage: float = 0.5,
    log: Counter[str] | None = None, funnel: dict[str, int] | None = None,
) -> list[Trade]:
    if name == "0":
        sig, exits = signals_existing(mk)
        return simulate(
            mk, sig, target_r=None, slippage=slippage, max_per_day=None, exit_bars=exits, log=log
        )
    p = replace(p, need_structure=name in "CD", need_filters=name == "D")
    d = prepare(*(mk.frames[k] for k in ("H4", "H1", "M15", "M5")), p)
    sig = signals_a(d) if name == "A" else signals_setups(d, funnel)
    return simulate(mk, sig, target_r=p.target_r, slippage=slippage, log=log)


def daily_stop(trades: list[Trade], limit_r: float = 4.0) -> list[Trade]:
    """Drop trades opened after the day's closed trades (all symbols) lost 1% = 4R."""
    out: list[Trade] = []
    for t in sorted(trades, key=lambda x: x.opened):
        day = t.opened // DAY
        lost = sum(x.r for x in out if x.closed // DAY == day and x.closed <= t.opened)
        if lost > -limit_r:
            out.append(t)
    return out


def stats(trades: list[Trade]) -> dict[str, float]:
    if not trades:
        return {"n": 0}
    r = np.array([t.r for t in sorted(trades, key=lambda x: x.closed)])
    eq = np.append(0.0, np.cumsum(r))
    run = worst = 0
    for v in r:
        run = run + 1 if v <= 0 else 0
        worst = max(worst, run)
    rng = np.random.default_rng(7)
    boot = rng.choice(r, (4000, len(r))).mean(axis=1)
    loss = -r[r <= 0].sum()
    return {
        "n": len(r), "win": float((r > 0).mean() * 100), "avg": float(r.mean()),
        "lo": float(np.quantile(boot, 0.025)), "hi": float(np.quantile(boot, 0.975)),
        "total": float(r.sum()), "pf": float(r[r > 0].sum() / loss) if loss else float("inf"),
        "dd": float((np.maximum.accumulate(eq) - eq).max()), "streak": worst,
        "cost": float(np.mean([t.cost_r for t in trades])),
        "hours": float(np.mean([(t.closed - t.opened) / 3600 for t in trades])),
    }


def line(label: str, trades: list[Trade]) -> str:
    s = stats(trades)
    if not s["n"]:
        return f"{label:<26} no trades"
    return (
        f"{label:<26} n={s['n']:<5.0f} win={s['win']:4.1f}%  avg={s['avg']:+.3f}R "
        f"[{s['lo']:+.2f},{s['hi']:+.2f}]  total={s['total']:+7.1f}R  PF={s['pf']:.2f}  "
        f"DD={s['dd']:5.1f}R  streak={s['streak']:<3.0f} cost={s['cost']:.2f}R  "
        f"hold={s['hours']:.1f}h"
    )


def to_market(
    symbol: str, raw: dict[str, Any], specs: Specs, sessions: tuple[str, ...]
) -> Market:
    def frame(tf: Timeframe) -> Frame:
        a = raw[tf]
        return Frame(
            tf, a["time"].astype(np.int64),
            *(a[k].astype(float) for k in ("open", "high", "low", "close")),
        )

    # M1 from its last long gap on (the terminal can return disjoint blocks), M5 before
    m1, m5 = raw["M1"], raw["M5"]
    gaps = np.flatnonzero(np.diff(m1["time"].astype(np.int64)) > 4 * DAY)
    if len(gaps):
        m1 = m1[gaps[-1] + 1 :]
    price = np.concatenate([m5[m5["time"] < m1["time"][0] // 300 * 300], m1])
    return Market(
        symbol, specs, price, {k: frame(k) for k in ("M5", "M15", "H1", "H4")}, sessions  # type: ignore[arg-type]
    )


def read_mt5(symbols: list[str], save_dir: Path) -> None:
    """Page M1..H4 history out of the running terminal into DIR/<symbol>.npz."""
    from app.config import WorkerConfig
    from app.mt5.client import MT5Client

    client = MT5Client(terminal_path=WorkerConfig().mt5_terminal_path)
    client.ensure_connected()
    save_dir.mkdir(parents=True, exist_ok=True)
    try:
        for sym in symbols:
            info = client.symbol_info(sym)
            out: dict[str, Any] = {
                "specs": np.array([
                    info.point, info.swap_long, info.swap_short,
                    (int(info.swap_rollover3days) - 1) % 7,  # MT5 counts from Sunday
                ])
            }
            for tf, const in TIMEFRAMES.items():
                parts, end = [], int(client.symbol_info_tick(sym).time)
                while len(parts) < 14:
                    rows = client.copy_rates_from(
                        sym, const, datetime.fromtimestamp(end, UTC), 50_000
                    )
                    if rows is None or len(rows) == 0:
                        break
                    parts.append(rows)
                    if len(rows) < 50_000 or int(rows[0]["time"]) >= end:
                        break
                    end = int(rows[0]["time"]) - 60
                a = np.concatenate(parts[::-1])
                _, ix = np.unique(a["time"], return_index=True)
                out[tf] = a[ix][:-1]  # the last candle is still forming
                print(sym, tf, len(out[tf]), datetime.fromtimestamp(int(a["time"][0]), UTC))
            np.savez(save_dir / f"{sym}.npz", **out)
    finally:
        client.shutdown()


SESSIONS = {
    "GOLD": ("LONDON", "LONDON_NY_OVERLAP", "NEW_YORK"),
    "CRYPTO": ("ASIAN", "LONDON", "LONDON_NY_OVERLAP", "NEW_YORK"),
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])  # type: ignore[union-attr]
    ap.add_argument("--symbols", default="XAUUSDm,BTCUSDm")
    ap.add_argument("--save-dir", type=Path)
    ap.add_argument("--data-dir", type=Path)
    ap.add_argument("--slippage", type=float, default=0.5, help="fraction of the spread")
    ap.add_argument("--final", action="store_true", help="also show the untouched last 20%%")
    ap.add_argument("--last-days", type=int, help="report only the last N days, unsplit")
    args = ap.parse_args(argv)
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if args.save_dir:
        read_mt5(symbols, args.save_dir)
    folder = args.data_dir or args.save_dir
    if folder is None:
        ap.error("use --save-dir (read MT5) or --data-dir (saved history)")

    results: dict[str, list[Trade]] = {v: [] for v in "0ABCD"}
    bounds: dict[str, tuple[int, int, int, int]] = {}
    for sym in symbols:
        with np.load(folder / f"{sym}.npz") as z:
            raw = {k: z[k] for k in z.files}
        point, long, short, triple = (float(x) for x in raw["specs"])
        specs = Specs(point, long, short, int(triple))
        mk = to_market(sym, raw, specs, SESSIONS[resolve_instrument_profile(sym).asset_class])
        # Every timeframe must exist: start where M1 and M5 both do, plus the warm-up
        start = max(int(mk.t1[0]), int(mk.frames["M5"].time[300]))
        end = int(mk.t1[-1])
        span = end - start
        bounds[sym] = (start, start + int(0.6 * span), start + int(0.8 * span), end)
        for v in "0ABCD":
            log: Counter[str] = Counter()
            funnel: dict[str, int] = {}
            got = run_variant(mk, v, SmartParams(), slippage=args.slippage, log=log, funnel=funnel)
            results[v] += [t for t in got if t.opened >= start]
            if v == "D":
                print(f"\n{sym} setups, full strategy: {funnel}\n  not traded: {dict(log)}")

    if args.last_days:
        print(f"\n=== last {args.last_days} days ===")
        for sym in symbols:
            b = bounds[sym][3]
            a = max(bounds[sym][0], b - args.last_days * DAY)
            print(f"{sym}  {datetime.fromtimestamp(a, UTC):%Y-%m-%d} .. "
                  f"{datetime.fromtimestamp(b, UTC):%Y-%m-%d}")
            for v in "0ABCD":
                ts = results[v] if v == "0" else daily_stop(results[v])
                print("  " + line(v, [t for t in ts if t.symbol == sym and a <= t.opened <= b]))
        return 0

    parts = ["development 60%", "validation 20%"] + (["final 20%"] if args.final else [])
    for n, part in enumerate(parts):
        print(f"\n=== {part} ===")
        for sym in symbols:
            a, b = bounds[sym][n], bounds[sym][n + 1]
            print(f"{sym}  {datetime.fromtimestamp(a, UTC):%Y-%m-%d} .. "
                  f"{datetime.fromtimestamp(b, UTC):%Y-%m-%d}")
            for v in "0ABCD":
                ts = results[v] if v == "0" else daily_stop(results[v])
                print("  " + line(v, [t for t in ts if t.symbol == sym and a <= t.opened < b]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
