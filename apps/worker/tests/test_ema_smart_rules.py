"""Ema-Smart-Strategy rules: swings, sweeps, BOS / CHoCH and causal setups."""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from app.market.structure import find_structure_breaks, find_sweeps, swing_highs, swing_lows
from app.strategy.ema_smart_rules import (
    SECONDS,
    Frame,
    Setup,
    SmartParams,
    Timeframe,
    find_setups,
    prepare,
)

START = 1_767_225_600  # 2026-01-01 00:00 UTC


def _arr(*v: float) -> np.ndarray:
    return np.array(v, dtype=float)


def test_swing_needs_three_lower_neighbours_on_each_side() -> None:
    lows = _arr(5, 4, 3, 1, 2, 3, 4, 5)
    assert swing_lows(lows) == [3]
    assert swing_highs(-lows) == [3]
    assert swing_lows(lows[:6]) == []  # the third candle after it has not closed


def _sweep_case(last: tuple[float, float, float]) -> list:
    """Swing low 100 at index 3, drift above it, then a (high, low, close) candle."""
    low = _arr(103, 102, 101, 100, 101, 102, 103, 103, last[1])
    high = np.append(low[:-1] + 1, last[0])
    close = np.append(low[:-1] + 0.5, last[2])
    return find_sweeps(high, low, close, np.full(9, 2.0))


def test_sweep_trades_below_and_closes_back_above() -> None:
    (s,) = _sweep_case((103, 99, 102))
    assert (s.side, s.level, s.extreme, s.penetration, s.swing_index) == (1, 100, 99, 1, 3)
    assert _sweep_case((103, 99, 99.5)) == []  # closed below the level
    assert _sweep_case((103, 100, 102)) == []  # touched, not traded beyond
    assert _sweep_case((103, 99.95, 102)) == []  # below 0.05 ATR
    assert _sweep_case((103, 97, 102)) == []  # more than 1 ATR


def test_a_swing_is_used_once_and_expires() -> None:
    low = _arr(103, 102, 101, 100, 101, 102, 103, 99.5, 102, 99, 102)
    high, close = low + 3, low + 1.5
    atr = np.full(len(low), 2.0)
    assert [s.index for s in find_sweeps(high, low, close, atr)] == [7]
    assert find_sweeps(high, low, close, atr, max_swing_age=3) == []


def test_bearish_sweep_mirrors() -> None:
    high = _arr(97, 98, 99, 100, 99, 98, 97, 97, 101)
    low = np.append(high[:-1] - 1, 97)
    close = np.append(high[:-1] - 0.5, 98)
    (s,) = find_sweeps(high, low, close, np.full(9, 2.0))
    assert (s.side, s.level, s.extreme) == (-1, 100, 101)


def _zigzag(points: list[float], legs: int = 4) -> np.ndarray:
    out: list[float] = []
    for a, b in zip(points, points[1:], strict=False):
        out += list(np.linspace(a, b, legs, endpoint=False))
    return np.array([*out, points[-1]])


def test_break_with_the_structure_is_bos_and_against_it_choch() -> None:
    rising = _zigzag([100, 110, 105, 115, 110, 130], 12)  # HH + HL, then a break up
    breaks = find_structure_breaks(rising + 0.1, rising - 0.1, rising)
    assert breaks[-1].side == 1 and breaks[-1].kind == "BOS"
    falling = _zigzag([125, 115, 120, 105, 110, 95, 118])  # LH + LL, then a break up
    last = find_structure_breaks(falling + 0.1, falling - 0.1, falling)[-1]
    assert last.side == 1 and last.kind == "CHOCH"


def test_a_level_breaks_once() -> None:
    c = _zigzag([100, 110, 104, 114, 113, 116])
    ups = [b.level for b in find_structure_breaks(c + 0.1, c - 0.1, c) if b.side == 1]
    assert len(ups) == len(set(ups))


# --------------------------------------------------------------- whole setups
def _market(seed: int, days: int = 120) -> dict[str, Frame]:
    """Trending random M5 walk, resampled so that all timeframes agree."""
    rng = np.random.default_rng(seed)
    n = days * 288
    steps = rng.normal(0, 1.0, (n, 5)) + 0.02 * np.sin(np.arange(n) / 9000)[:, None]
    path = 3000 + np.cumsum(steps.ravel()).reshape(n, 5)
    o = np.append(3000.0, path[:-1, -1])
    full = np.column_stack([o, path])
    frames = {}
    for tf in ("M5", "M15", "H1", "H4"):
        k = SECONDS[tf] // 300  # type: ignore[index]
        b = full[: n // k * k].reshape(n // k, k * 6)
        frames[tf] = Frame(
            tf, START + np.arange(n // k, dtype=np.int64) * k * 300,  # type: ignore[arg-type]
            b[:, 0], b.max(axis=1), b.min(axis=1), b[:, -1],
        )
    return frames


def _cut(f: Frame, end: int, keep: int | None = None) -> Frame:
    b = int(np.searchsorted(f.end, end, side="right"))
    a = 0 if keep is None else max(0, b - keep)
    return Frame(f.tf, *(x[a:b] for x in (f.time, f.open, f.high, f.low, f.close)))


def _setups(fr: dict[str, Frame], p: SmartParams) -> list[Setup]:
    order: tuple[Timeframe, ...] = ("H4", "H1", "M15", "M5")
    return find_setups(prepare(*(fr[k] for k in order), p))


LOOSE = SmartParams(adx_min=0.0)


def _entries(setups: list[Setup]) -> dict[tuple[int, int, int], tuple[float, float]]:
    return {
        (s.sweep_time, s.side, e.close_time): (e.close, round(e.stop_base, 6))
        for s in setups
        for e in s.entries
    }


def test_no_look_ahead_and_the_worker_window_gives_the_same_signals() -> None:
    fr = _market(3)
    full = _entries(_setups(fr, LOOSE))
    assert len(full) >= 8
    for key in list(full)[-8:]:
        now = key[2]
        # Only what had closed by then
        past = _entries(_setups({k: _cut(f, now) for k, f in fr.items()}, LOOSE))
        assert past == {k: v for k, v in full.items() if k[2] <= now}
        # Only the candles the worker fetches: indicators differ in the last digits
        window = {k: _cut(f, now, 720 if k == "M5" else 600) for k, f in fr.items()}
        live = _entries(_setups(window, LOOSE))
        assert key in live and abs(live[key][1] - full[key][1]) < 0.05


def test_entries_obey_every_rule() -> None:
    fr = _market(3)
    d = prepare(fr["H4"], fr["H1"], fr["M15"], fr["M5"], LOOSE)
    setups = find_setups(d)
    assert {s.end for s in setups} >= {"TREND_LOST", "SWEEP_INVALIDATED", "EXPIRED"}
    for s in setups:
        known = s.sweep_time + 900
        for e in s.entries:
            assert known < e.close_time <= known + 12 * 300
            assert d.trend_at_m5[e.m5_index] == s.side
            assert s.structure_time is not None and s.structure_time + 300 <= e.close_time
            band = d.upper5 if s.side == 1 else d.lower5
            assert (e.close - band[e.m5_index]) * s.side > 0
            assert 0 < (e.close - e.stop_base) * s.side <= 2.5 * e.atr + 1e-9
            assert (s.sweep_extreme - e.stop_base) * s.side > 0
            assert 50 <= e.evidence["score"] <= 100


def test_adx_filter() -> None:
    fr = _market(3)
    loose, strict = _setups(fr, LOOSE), _setups(fr, replace(LOOSE, adx_min=22))
    assert all(e.evidence["adx"] >= 22 for s in strict for e in s.entries)
    assert len(_entries(strict)) < len(_entries(loose))
