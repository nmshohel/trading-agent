"""Causal market-structure detection on closed candles: swings, sweeps, BOS / CHoCH.

Everything here works on plain arrays and never looks ahead: a swing is usable only
after its `right` candles have closed, and each event is stamped with the index of the
candle whose close made it known.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

Floats = NDArray[np.float64]
Side = Literal[1, -1]  # 1 = BUY / bullish, -1 = SELL / bearish
BreakKind = Literal["BOS", "CHOCH"]


@dataclass(frozen=True)
class Sweep:
    index: int  # the sweep candle
    side: Side
    level: float  # the swept swing low (BUY) or swing high (SELL)
    swing_index: int
    extreme: float  # low (BUY) or high (SELL) of the sweep candle
    penetration: float


@dataclass(frozen=True)
class StructureBreak:
    index: int  # the candle that closed beyond the level
    side: Side
    level: float
    kind: BreakKind


def swing_lows(lows: Floats, left: int = 3, right: int = 3) -> list[int]:
    """Indices whose low is below the `left` lows before and not above the `right` after."""
    out = []
    for i in range(left, len(lows) - right):
        if lows[i] < lows[i - left : i].min() and lows[i] <= lows[i + 1 : i + right + 1].min():
            out.append(i)
    return out


def swing_highs(highs: Floats, left: int = 3, right: int = 3) -> list[int]:
    return swing_lows(-highs, left, right)


def find_sweeps(
    highs: Floats,
    lows: Floats,
    closes: Floats,
    atr: Floats,
    *,
    left: int = 3,
    right: int = 3,
    max_swing_age: int = 48,
    min_penetration_atr: float = 0.05,
    max_penetration_atr: float = 1.0,
) -> list[Sweep]:
    """One-candle sweeps of the most recent confirmed, untouched swing.

    A swing is used up by the first later candle that trades beyond it, whether or not
    that candle makes a valid sweep.
    """
    out: list[Sweep] = []
    for side in (1, -1):
        # Mirror SELL so both sides read as "low swept, close back above"
        low = lows if side == 1 else -highs
        close = closes if side == 1 else -closes
        swings = set(swing_lows(low, left, right))
        active: list[int] = []  # untouched confirmed swings, newest last (highest low last)
        for k in range(len(low)):
            confirmed = k - right - 1  # its last right-hand candle closed before candle k
            if confirmed in swings:
                active.append(confirmed)
            if not active or low[k] >= low[active[-1]]:
                continue
            swing = active[-1]
            while active and low[k] < low[active[-1]]:
                active.pop()
            level = float(low[swing])
            depth = level - float(low[k])
            if (
                close[k] > level
                and k - swing <= max_swing_age
                and atr[k] == atr[k]
                and min_penetration_atr * atr[k] <= depth <= max_penetration_atr * atr[k]
            ):
                out.append(
                    Sweep(k, side, side * level, swing, side * float(low[k]), depth)  # type: ignore[arg-type]
                )
    return sorted(out, key=lambda s: (s.index, -s.side))


def find_structure_breaks(
    highs: Floats, lows: Floats, closes: Floats, *, left: int = 3, right: int = 3
) -> list[StructureBreak]:
    """First close beyond the most recent confirmed swing, named by the prior structure.

    Bullish structure = the last two swing highs and lows both rise, bearish = both fall.
    A break with the structure is a BOS; against it, or from neutral, a CHoCH.
    """
    is_high = set(swing_highs(highs, left, right))
    is_low = set(swing_lows(lows, left, right))
    sh: list[int] = []
    sl: list[int] = []
    high_open = low_open = False  # the newest swing has not been closed beyond yet
    out: list[StructureBreak] = []
    for m in range(len(closes)):
        i = m - right - 1
        if i in is_high:
            sh.append(i)
            high_open = not bool((closes[i + 1 : m] > highs[i]).any())
        if i in is_low:
            sl.append(i)
            low_open = not bool((closes[i + 1 : m] < lows[i]).any())
        state = 0
        if len(sh) > 1 and len(sl) > 1:
            up = highs[sh[-1]] > highs[sh[-2]], lows[sl[-1]] > lows[sl[-2]]
            down = highs[sh[-1]] < highs[sh[-2]], lows[sl[-1]] < lows[sl[-2]]
            state = 1 if all(up) else -1 if all(down) else 0
        if high_open and closes[m] > highs[sh[-1]]:
            high_open = False
            kind: BreakKind = "BOS" if state == 1 else "CHOCH"
            out.append(StructureBreak(m, 1, float(highs[sh[-1]]), kind))
        if low_open and closes[m] < lows[sl[-1]]:
            low_open = False
            kind = "BOS" if state == -1 else "CHOCH"
            out.append(StructureBreak(m, -1, float(lows[sl[-1]]), kind))
    return out
