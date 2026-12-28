"""Rules of Ema-Smart-Strategy as pure functions over closed candles.

The worker (a recent window) and the backtest (full history) call the same
`find_setups`, so both see the same signals. Specification:
docs/ema20-smart-pullback-strategy-requirements.md.

  H4 + H1 trend aligned -> M15 pullback into the EMA20 channel -> M15 liquidity sweep
  -> M5 BOS / CHoCH -> M5 close beyond the EMA20 band -> ADX / ATR filters
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
import pandas as pd

from app.market.indicators import compute_adx, compute_atr, compute_ema
from app.market.structure import Floats, Side, find_structure_breaks, find_sweeps

Timeframe = Literal["M5", "M15", "H1", "H4"]
SECONDS: dict[Timeframe, int] = {"M5": 300, "M15": 900, "H1": 3600, "H4": 14400}
SetupEnd = Literal[
    "OPEN", "TREND_LOST", "SWEEP_INVALIDATED", "REPLACED", "EXPIRED", "STOP_TOO_WIDE"
]


@dataclass(frozen=True)
class SmartParams:
    ema_fast: int = 50
    ema_slow: int = 200
    slope_bars: int = 6
    channel: int = 20
    pullback_max_age: int = 8
    swing_left: int = 3
    swing_right: int = 3
    swing_max_age: int = 48
    sweep_min_atr: float = 0.05
    sweep_max_atr: float = 1.0
    expiry_bars: int = 12
    adx_min: float = 22.0
    atr_period: int = 14
    atr_median_bars: int = 96
    atr_ratio_min: float = 0.5
    atr_ratio_max: float = 3.0
    stop_buffer_atr: float = 0.2
    max_stop_atr: float = 2.5
    target_r: float = 2.0
    # Backtest variants switch these off to measure what each one adds
    need_structure: bool = True
    need_filters: bool = True


@dataclass
class Frame:
    """Closed candles of one timeframe; `time` = open time in epoch seconds (UTC)."""

    tf: Timeframe
    time: np.ndarray[Any, np.dtype[np.int64]]
    open: Floats
    high: Floats
    low: Floats
    close: Floats

    @property
    def end(self) -> np.ndarray[Any, np.dtype[np.int64]]:
        return self.time + SECONDS[self.tf]

    def __len__(self) -> int:
        return len(self.time)


@dataclass(frozen=True)
class Entry:
    """An M5 close on which every price condition of a setup holds."""

    m5_index: int
    close_time: int  # epoch seconds
    close: float
    stop_base: float  # sweep extreme -/+ buffer; a SELL adds the spread
    atr: float
    evidence: dict[str, Any]


@dataclass
class Setup:
    side: Side
    sweep_time: int  # open time of the M15 sweep candle
    sweep_level: float
    sweep_extreme: float
    end: SetupEnd = "OPEN"
    end_time: int | None = None
    structure_time: int | None = None
    entries: list[Entry] = field(default_factory=list)


def ema(values: Floats, period: int) -> Floats:
    return compute_ema(pd.Series(values), period).to_numpy(dtype=float)


def trend(frame: Frame, p: SmartParams) -> np.ndarray[Any, np.dtype[np.int64]]:
    """+1 / -1 / 0 per candle: close, EMA50 and EMA200 stacked and EMA50 sloping."""
    fast, slow = ema(frame.close, p.ema_fast), ema(frame.close, p.ema_slow)
    prior = np.full(len(fast), np.nan)
    prior[p.slope_bars :] = fast[: -p.slope_bars]
    up = (fast > slow) & (fast > prior) & (frame.close > fast)
    down = (fast < slow) & (fast < prior) & (frame.close < fast)
    return np.where(up, 1, np.where(down, -1, 0))


def last_closed(frame: Frame, at: Any) -> Any:
    """Index of the newest candle of `frame` closed at time(s) `at` (-1 = none)."""
    return np.searchsorted(frame.end, at, side="right") - 1


@dataclass
class Prepared:
    """Indicators of all four timeframes, aligned to M5 closes without look-ahead."""

    p: SmartParams
    m5: Frame
    m15: Frame
    trend_at_m5: np.ndarray[Any, np.dtype[np.int64]]  # aligned H4+H1 trend, else 0
    trend_at_m15: np.ndarray[Any, np.dtype[np.int64]]
    m15_of_m5: np.ndarray[Any, np.dtype[np.int64]]
    upper5: Floats
    lower5: Floats
    upper15: Floats
    lower15: Floats
    atr15: Floats
    atr_ratio: Floats
    adx15: Floats


def _aligned(h4: Frame, h1: Frame, at: Any, p: SmartParams) -> Any:
    out = np.zeros(len(at), dtype=np.int64)
    i4, i1 = last_closed(h4, at), last_closed(h1, at)
    ok = (i4 >= 0) & (i1 >= 0)
    t4, t1 = trend(h4, p)[i4], trend(h1, p)[i1]
    same = ok & (t4 == t1)
    out[same] = t4[same]
    return out


def prepare(h4: Frame, h1: Frame, m15: Frame, m5: Frame, p: SmartParams) -> Prepared:
    hi, lo, cl = pd.Series(m15.high), pd.Series(m15.low), pd.Series(m15.close)
    atr = compute_atr(hi, lo, cl, p.atr_period)
    median = atr.rolling(p.atr_median_bars).median()
    return Prepared(
        p=p,
        m5=m5,
        m15=m15,
        trend_at_m5=_aligned(h4, h1, m5.end, p),
        trend_at_m15=_aligned(h4, h1, m15.end, p),
        m15_of_m5=last_closed(m15, m5.end),
        upper5=ema(m5.high, p.channel),
        lower5=ema(m5.low, p.channel),
        upper15=ema(m15.high, p.channel),
        lower15=ema(m15.low, p.channel),
        atr15=atr.to_numpy(dtype=float),
        atr_ratio=(atr / median).to_numpy(dtype=float),
        adx15=compute_adx(hi, lo, cl, p.atr_period).to_numpy(dtype=float),
    )


def pulled_back(d: Prepared, side: Side, k: int) -> bool:
    """The channel was touched by M15 candle `k` or one of the few before it."""
    s = slice(max(0, k - d.p.pullback_max_age), k + 1)
    if side == 1:
        return bool((d.m15.low[s] <= d.upper15[s]).any())
    return bool((d.m15.high[s] >= d.lower15[s]).any())


def beyond_band(d: Prepared, side: Side, m: int) -> bool:
    c = d.m5.close[m]
    return bool(c > d.upper5[m]) if side == 1 else bool(c < d.lower5[m])


def filters_pass(d: Prepared, k: int) -> bool:
    ratio = d.atr_ratio[k]
    return bool(d.adx15[k] >= d.p.adx_min and d.p.atr_ratio_min <= ratio <= d.p.atr_ratio_max)


def score(d: Prepared, setup: Setup, k: int, m: int, k_entry: int, brk: int | None) -> int:
    """Informational 0-100 score (the spread part is scored full: it is unknown here)."""

    def body(o: float, h: float, lo: float, c: float) -> bool:
        return h > lo and abs(c - o) >= 0.5 * (h - lo)

    f, g = d.m15, d.m5
    s = slice(max(0, k - d.p.pullback_max_age), k + 1)
    if setup.side == 1:
        deep = bool((f.low[s] <= d.lower15[s]).any())
        place = (f.close[k] - f.low[k]) / max(f.high[k] - f.low[k], 1e-12)
    else:
        deep = bool((f.high[s] >= d.upper15[s]).any())
        place = (f.high[k] - f.close[k]) / max(f.high[k] - f.low[k], 1e-12)
    b = m if brk is None else brk
    checks = [
        (30, True),
        (15, deep),
        (15, place >= 2 / 3),
        (15, body(g.open[b], g.high[b], g.low[b], g.close[b])),
        (10, bool(d.adx15[k_entry] >= 25)),
        (5, body(g.open[m], g.high[m], g.low[m], g.close[m])),
        (5, True),
        (5, bool(0.8 <= d.atr_ratio[k_entry] <= 2.0)),
    ]
    return int(round(sum(w if ok else w / 2 for w, ok in checks)))


def find_setups(d: Prepared, funnel: dict[str, int] | None = None) -> list[Setup]:
    """Every sweep with its fate and the M5 closes on which it could be entered."""
    p, m5, m15 = d.p, d.m5, d.m15
    count = funnel if funnel is not None else {}

    def seen(step: str) -> None:
        count[step] = count.get(step, 0) + 1

    sweeps = find_sweeps(
        m15.high, m15.low, m15.close, d.atr15,
        left=p.swing_left, right=p.swing_right, max_swing_age=p.swing_max_age,
        min_penetration_atr=p.sweep_min_atr, max_penetration_atr=p.sweep_max_atr,
    )
    breaks = {
        (b.index, b.side): b
        for b in find_structure_breaks(
            m5.high, m5.low, m5.close, left=p.swing_left, right=p.swing_right
        )
    }
    valid = []
    for s in sweeps:
        seen("1 sweeps")
        if d.trend_at_m15[s.index] != s.side:
            continue
        seen("2 with H4+H1 trend")
        if not pulled_back(d, s.side, s.index):
            continue
        seen("3 after a pullback")
        valid.append(s)

    out: list[Setup] = []
    m5_end = m5.end
    for n, s in enumerate(valid):
        born = int(m15.time[s.index])
        known = born + SECONDS["M15"]
        setup = Setup(s.side, born, s.level, s.extreme)
        out.append(setup)
        replaced = next(
            (int(m15.time[x.index]) + SECONDS["M15"] for x in valid[n + 1 :] if x.side == s.side),
            None,
        )
        brk = None
        first = int(np.searchsorted(m5_end, known, side="right"))
        for m in range(first, len(m5)):
            now = int(m5_end[m])
            # A newer sweep takes over from the first M5 close after it is known
            if replaced is not None and now > replaced:
                setup.end = "REPLACED"
            elif now > known + p.expiry_bars * SECONDS["M5"]:
                setup.end = "EXPIRED"
            elif d.trend_at_m5[m] != s.side:
                setup.end = "TREND_LOST"
            elif (m5.close[m] - s.extreme) * s.side < 0:
                setup.end = "SWEEP_INVALIDATED"
            if setup.end != "OPEN":
                setup.end_time = now
                break
            found = breaks.get((m, s.side))
            if found is not None and brk is None:
                brk = found
                setup.structure_time = int(m5.time[m])
                seen("4 M5 structure break")
            if p.need_structure and brk is None:
                continue
            if not beyond_band(d, s.side, m):
                continue
            if not p.need_structure and beyond_band(d, s.side, m - 1):
                continue  # without a structure break only the first close counts
            k = int(d.m15_of_m5[m])
            if p.need_filters and not filters_pass(d, k):
                continue
            atr = float(d.atr15[k])
            stop = s.extreme - s.side * p.stop_buffer_atr * atr
            if (m5.close[m] - stop) * s.side > p.max_stop_atr * atr:
                setup.end, setup.end_time = "STOP_TOO_WIDE", now
                break
            if not setup.entries:
                seen("5 entry signal")
            setup.entries.append(
                Entry(
                    m5_index=m, close_time=now, close=float(m5.close[m]), stop_base=stop, atr=atr,
                    evidence={
                        "structure": brk.kind if brk else None,
                        "brokenLevel": brk.level if brk else None,
                        "sweepLevel": s.level,
                        "sweepExtreme": s.extreme,
                        "sweepPenetration": s.penetration,
                        "emaHigh": float(d.upper5[m]),
                        "emaLow": float(d.lower5[m]),
                        "adx": round(float(d.adx15[k]), 2),
                        "atr": atr,
                        "atrRatio": round(float(d.atr_ratio[k]), 3),
                        "score": score(d, setup, s.index, m, k, brk.index if brk else None),
                    },
                )
            )
    return out
