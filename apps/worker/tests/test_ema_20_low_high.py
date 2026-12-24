"""Ema-20-Low-High: M5 EMA20(high)/EMA20(low) channel entries and the band-close exit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.jobs.indicator_exit import EXIT_RULE_STRATEGIES, IndicatorExitTracker, run_indicator_exits
from app.mt5.client import MT5Client
from app.mt5.execution import proposal_comment
from app.mt5.market_data import CandleBar
from app.queue.locks import ExecutionLockManager
from app.strategy.ema_20_low_high import Ema20LowHighStrategy, ema_band_exit_due, ema_bands
from app.strategy.registry import MULTI_SYMBOL_STRATEGIES, build_multi_symbol_strategy
from app.strategy.signal import StrategyContext
from tests.test_ema_21_144 import FakeEventApi, FakeMT5WithRates, _position
from tests.test_phase7_execution import FakeRedis, _cfg

D = Decimal
SYMBOL = "XAUUSDm"
BREAK_BAR = datetime(2026, 12, 9, 13, 0, tzinfo=UTC)  # Wednesday, London/NY overlap
FLAT = [2000.0 + (0.2 if i % 2 else -0.2) for i in range(100)]


def _m15(up: bool, last_start: datetime = BREAK_BAR) -> list[CandleBar]:
    """260 closed M15 bars trending up (or down): close > EMA50 > EMA200, EMA50 rising."""
    closes = [1900 + 0.4 * i if up else 2100 - 0.4 * i for i in range(260)]
    n = len(closes)
    return [
        CandleBar(
            symbol=SYMBOL, timeframe="M15",
            candle_time=last_start - timedelta(minutes=15 * (n - i)),
            open=D(f"{c:.2f}"), high=D(f"{c + 0.5:.2f}"), low=D(f"{c - 0.5:.2f}"),
            close=D(f"{c:.2f}"), volume=D("100"),
        )
        for i, c in enumerate(closes)
    ]


def _bars(closes: list[float], last_start: datetime = BREAK_BAR) -> list[CandleBar]:
    n = len(closes)
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        out.append(
            CandleBar(
                symbol=SYMBOL, timeframe="M5",
                candle_time=last_start - timedelta(minutes=5 * (n - 1 - i)),
                open=D(f"{o:.2f}"), high=D(f"{max(o, c) + 0.5:.2f}"),
                low=D(f"{min(o, c) - 0.5:.2f}"), close=D(f"{c:.2f}"), volume=D("100"),
            )
        )
    return out


def _ctx(bars: list[CandleBar], **over: Any) -> StrategyContext:
    last = float(bars[-1].close)
    up = float(bars[-1].close) >= 2000
    base: dict[str, Any] = dict(
        symbol=SYMBOL, m15_bars=_m15(up, bars[-1].candle_time), m5_bars=bars[-200:],
        m5_history_bars=bars,
        current_bid=D(f"{last:.2f}"), current_ask=D(f"{last + 0.2:.2f}"),
        max_spread=D("0.50"), now_utc=bars[-1].candle_time + timedelta(minutes=5, seconds=20),
    )
    base.update(over)
    return StrategyContext(**base)


def test_buy_on_first_close_above_ema20_high() -> None:
    bars = _bars(FLAT + [2003.0])
    cand = Ema20LowHighStrategy().evaluate(_ctx(bars))
    assert cand is not None
    assert cand.direction == "BUY" and cand.timeframe == "M5"
    assert cand.strategy_name == "Ema-20-Low-High"
    assert cand.stop_loss < D(str(cand.indicators["emaLow"]))  # SL beyond the low band
    assert cand.reward_risk == D("10.00")
    assert cand.indicators["exitRule"] == "EMA20_BAND_CLOSE"


def test_sell_on_first_close_below_ema20_low() -> None:
    bars = _bars(FLAT + [1997.0])
    cand = Ema20LowHighStrategy().evaluate(_ctx(bars))
    assert cand is not None
    assert cand.direction == "SELL"
    assert cand.stop_loss > D(str(cand.indicators["emaHigh"]))  # SL beyond the high band


def test_no_trade_inside_channel_stale_or_wrong_symbol() -> None:
    strat = Ema20LowHighStrategy()
    assert strat.evaluate(_ctx(_bars(FLAT))) is None  # closes inside the channel
    bars = _bars(FLAT + [2003.0])
    late = bars[-1].candle_time + timedelta(minutes=15)
    assert strat.evaluate(_ctx(bars, now_utc=late)) is None  # stale signal
    assert strat.evaluate(_ctx(bars, symbol="XAGUSDm")) is None  # Gold only


def test_only_in_london_new_york_overlap() -> None:
    strat = Ema20LowHighStrategy()
    for hour, ok in ((11, False), (12, True), (15, True), (16, False), (19, False)):
        start = datetime(2026, 12, 9, hour, 0, tzinfo=UTC) - timedelta(minutes=5)
        bars = _bars(FLAT + [2003.0], last_start=start)  # signal read at hh:00:20
        assert (strat.evaluate(_ctx(bars)) is not None) is ok, hour


def test_fresh_break_needs_previous_close_inside() -> None:
    bars = _bars(FLAT + [2003.0, 2004.0])  # second close above the band in a row
    assert Ema20LowHighStrategy().evaluate(_ctx(bars)) is None
    cand = Ema20LowHighStrategy(fresh_break=False).evaluate(_ctx(bars))
    assert cand is not None and cand.direction == "BUY"


def test_m15_trend_filter() -> None:
    buy = _bars(FLAT + [2003.0])
    sell = _bars(FLAT + [1997.0])
    strat = Ema20LowHighStrategy()
    assert strat.m15_trend == "strict"
    assert strat.evaluate(_ctx(buy, m15_bars=_m15(up=False))) is None  # BUY against M15
    assert strat.evaluate(_ctx(sell, m15_bars=_m15(up=True))) is None  # SELL against M15
    assert strat.evaluate(_ctx(buy, m15_bars=[])) is None  # no M15 trend known
    assert strat.evaluate(_ctx(sell, m15_bars=_m15(up=False))) is not None
    ema = Ema20LowHighStrategy(m15_trend="ema")
    assert ema.evaluate(_ctx(buy, m15_bars=_m15(up=True))) is not None
    assert ema.evaluate(_ctx(buy, m15_bars=_m15(up=False))) is None
    off = Ema20LowHighStrategy(m15_trend="off")
    assert off.evaluate(_ctx(buy, m15_bars=_m15(up=False))) is not None


def test_registry_builds_ema_20_low_high() -> None:
    assert "Ema-20-Low-High" in MULTI_SYMBOL_STRATEGIES
    assert "Ema-20-Low-High" in EXIT_RULE_STRATEGIES
    strat = build_multi_symbol_strategy(
        "Ema-20-Low-High", parameters={"emaPeriod": 20, "freshBreak": False, "m15Trend": "ema"}
    )
    assert isinstance(strat, Ema20LowHighStrategy)
    assert strat.fresh_break is False and strat.trades_symbol("XAUUSDc")
    assert strat.m15_trend == "ema" and strat.stop_buffer_atr == D("1.0")
    assert strat.sessions == ["LONDON_NY_OVERLAP"]


def test_band_exit_rule_direction() -> None:
    up = _bars(FLAT + [2003.0])
    down = _bars(FLAT + [1997.0])
    inside = _bars(FLAT)
    assert ema_band_exit_due(up, "SELL") and not ema_band_exit_due(up, "BUY")
    assert ema_band_exit_due(down, "BUY") and not ema_band_exit_due(down, "SELL")
    assert not ema_band_exit_due(inside, "BUY") and not ema_band_exit_due(inside, "SELL")
    high, low = ema_bands(inside)
    assert float(low.iloc[-1]) < 2000 < float(high.iloc[-1])


def test_exit_job_closes_tracked_buy_on_close_below_ema20_low(tmp_path: Path) -> None:
    last = datetime(2026, 12, 9, 13, 50, tzinfo=UTC)
    fake = FakeMT5WithRates(
        FLAT + [1997.0], last,
        positions=[_position(proposal_comment("prop_band_1"), opened=last - timedelta(minutes=30))],
    )
    tracker = IndicatorExitTracker(tmp_path / "state.json")
    tracker.track(proposal_id="prop_band_1", strategy="Ema-20-Low-High", symbol="XAUUSDc",
                  direction="BUY")
    api = FakeEventApi()
    closed = run_indicator_exits(
        client=MT5Client(mt5_module=fake), api=api, config=_cfg(),  # type: ignore[arg-type]
        locks=ExecutionLockManager("redis://unused", redis_client=FakeRedis()),
        tracker=tracker, offset_seconds=0, checked={},
        now_utc=last + timedelta(minutes=5, seconds=10),
    )
    assert closed == 1
    req = fake.sent_requests[0]
    assert req["position"] == 777 and req["type"] == 1  # SELL closes the BUY
    assert "EMA20(low)" in api.events[0]["message"]
