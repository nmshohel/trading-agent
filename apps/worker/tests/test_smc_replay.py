"""Smoke + correctness tests for the SMC multi-symbol replay backtest."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.mt5.market_data import CandleBar
from app.strategy.signal import SetupCandidate, StrategyContext, build_dedup_key
from backtest.smc_replay import ReplayConfig, _check_exit, _Open, replay_symbols, resample


class EveryBarStub:
    """Signals BUY on every evaluated M3 bar (exercises the replay's own limits)."""

    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        if not ctx.m3_bars or len(ctx.m15_bars) < 2:
            return None
        last = ctx.m3_bars[-1]
        risk = Decimal("1.00") if ctx.symbol.startswith("XAU") else Decimal("60")
        key = build_dedup_key(strategy_id="stub", symbol=ctx.symbol, timeframe="M3",
                              candle_time=last.candle_time, direction="BUY")
        return SetupCandidate(
            strategy_id="stub", strategy_name="stub", strategy_version="0", symbol=ctx.symbol,
            timeframe="M3", direction="BUY", candle_time=last.candle_time,
            entry_reference=ctx.current_ask, stop_loss=ctx.current_ask - risk,
            take_profit=ctx.current_ask + risk * 2, reward_risk=Decimal("2"), dedup_key=key,
            deterministic_reasons=["stub"], invalidation_rules=["stub"],
            indicators={"grade": "B"},
        )


def _m1_walk(symbol: str, start: float, step: float, n: int, seed: int) -> list[CandleBar]:
    rng = random.Random(seed)
    t0 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)  # Monday
    price = start
    bars = []
    for i in range(n):
        drift = step * 0.15 if (i // 600) % 2 == 0 else -step * 0.12
        o = price
        c = o + drift + rng.gauss(0, step)
        h = max(o, c) + abs(rng.gauss(0, step / 2))
        low = min(o, c) - abs(rng.gauss(0, step / 2))
        bars.append(
            CandleBar(
                symbol=symbol,
                timeframe="M1",
                candle_time=t0 + timedelta(minutes=i),
                open=Decimal(f"{o:.2f}"),
                high=Decimal(f"{h:.2f}"),
                low=Decimal(f"{low:.2f}"),
                close=Decimal(f"{c:.2f}"),
                volume=Decimal(str(rng.randint(50, 200))),
            )
        )
        price = c
    return bars


def test_resample_aligns_buckets_and_ohlc() -> None:
    m1 = _m1_walk("XAUUSDc", 2600, 0.4, 30, seed=1)
    m3 = resample(m1, 3, "M3")
    assert len(m3) == 10
    assert m3[0].open == m1[0].open and m3[0].close == m1[2].close
    assert m3[0].high == max(b.high for b in m1[:3])
    assert all(b.candle_time.minute % 3 == 0 for b in m3)


def test_sell_exit_accounts_for_spread() -> None:
    t = datetime(2026, 11, 2, 13, tzinfo=UTC)
    pos = _Open("XAUUSDc", "SELL", t, Decimal("100"), Decimal("101"), Decimal("98"),
                Decimal("1"), "A", spread=Decimal("0.2"))
    bar = CandleBar(symbol="XAUUSDc", timeframe="M1", candle_time=t, open=Decimal("100"),
                    high=Decimal("100.85"), low=Decimal("99.9"), close=Decimal("100.1"),
                    volume=Decimal("1"))
    assert _check_exit(pos, bar) == (Decimal("101"), "SL")  # ask 101.05 hits SL


def test_replay_runs_multi_symbol_and_respects_limits() -> None:
    days = 5 * 1440
    data = {
        "XAUUSDc": _m1_walk("XAUUSDc", 2600, 0.45, days, seed=7),
        "BTCUSDc": _m1_walk("BTCUSDc", 90000, 25.0, days, seed=8),
    }
    cfg = ReplayConfig(max_daily_trades=7, max_trades_per_symbol=3)
    report = replay_symbols(data, cfg, strategy=EveryBarStub())  # type: ignore[arg-type]
    assert report.total >= 10
    per_day: dict[object, int] = {}
    per_sym_day: dict[tuple[object, str], int] = {}
    for t in report.trades:
        d = t.opened_at.date()
        per_day[d] = per_day.get(d, 0) + 1
        per_sym_day[(d, t.symbol)] = per_sym_day.get((d, t.symbol), 0) + 1
        assert t.exit_reason in ("SL", "TP", "END_OF_DATA")
        if t.exit_reason == "SL":
            assert t.r_multiple <= 0
        if t.exit_reason == "TP":
            assert t.r_multiple > Decimal("1.5")
    assert all(v <= 7 for v in per_day.values())
    assert all(v <= 3 for v in per_sym_day.values())
    # No overlapping trades on the same symbol
    for sym in data:
        ts = sorted((t for t in report.trades if t.symbol == sym), key=lambda x: x.opened_at)
        for a, b in zip(ts, ts[1:], strict=False):
            assert b.opened_at >= a.closed_at
