"""Ema-20-Low-High: M5 EMA20(high)/EMA20(low) channel entries and the band-close exit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.jobs.indicator_exit import EXIT_RULE_STRATEGIES, IndicatorExitTracker, run_indicator_exits
from app.market.features import BlackoutWindowSpec
from app.mt5.client import MT5Client
from app.mt5.execution import proposal_comment
from app.mt5.market_data import TIMEFRAME_MAP, CandleBar
from app.queue.locks import ExecutionLockManager
from app.strategy.ema_20_low_high import Ema20LowHighStrategy, ema_band_exit_due, ema_bands
from app.strategy.registry import MULTI_SYMBOL_STRATEGIES, build_multi_symbol_strategy
from app.strategy.signal import StrategyContext
from tests.test_phase7_execution import FakeMT5Execution, FakeRedis, _cfg

D = Decimal
SYMBOL = "BTCUSDm"  # bands on M5; Gold reads them on M15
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
    # No instrument filter of its own: Silver / BTC trade when the Settings allow them
    assert strat.evaluate(_ctx(bars, symbol="XAGUSDm")) is not None


def test_trading_hours_come_from_the_instrument_sessions_only() -> None:
    strat = Ema20LowHighStrategy()
    cases = (
        (["LONDON_NY_OVERLAP"], ((11, False), (12, True), (15, True), (16, False))),
        (["ASIAN"], ((3, True), (13, False))),
        (["ALL"], ((3, True), (13, True), (19, True))),
    )
    for sessions, hours in cases:
        for hour, ok in hours:
            start = datetime(2026, 12, 9, hour, 0, tzinfo=UTC) - timedelta(minutes=5)
            bars = _bars(FLAT + [2003.0], last_start=start)  # signal read at hh:00:20
            ctx = _ctx(bars, allowed_sessions=sessions)
            assert (strat.evaluate(ctx) is not None) is ok, (sessions, hour)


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
    assert strat.fresh_break is False
    assert strat.m15_trend == "ema" and strat.stop_buffer_atr == D("1.0")


def test_band_exit_rule_direction() -> None:
    up = _bars(FLAT + [2003.0])
    down = _bars(FLAT + [1997.0])
    inside = _bars(FLAT)
    assert ema_band_exit_due(up, "SELL") and not ema_band_exit_due(up, "BUY")
    assert ema_band_exit_due(down, "BUY") and not ema_band_exit_due(down, "SELL")
    assert not ema_band_exit_due(inside, "BUY") and not ema_band_exit_due(inside, "SELL")
    high, low = ema_bands(inside)
    assert float(low.iloc[-1]) < 2000 < float(high.iloc[-1])


# ------------------------------------------------------------------ exit job
class FakeMT5WithRates(FakeMT5Execution):
    def __init__(self, closes: list[float], last_start: datetime, **kw: Any) -> None:
        super().__init__(**kw)
        self.rates = [
            {"time": int(b.candle_time.timestamp()), "open": float(b.open),
             "high": float(b.high), "low": float(b.low), "close": float(b.close),
             "tick_volume": 100}
            for b in _bars(closes, last_start)
        ]

    def copy_rates_from_pos(self, symbol: str, tf: int, start: int, count: int) -> Any:
        return self.rates[-count:]


class FakeEventApi:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def send_event(self, **kw: Any) -> dict[str, Any]:
        self.events.append(kw)
        return {}


def _position(comment: str, opened: datetime, ticket: int = 777) -> Any:
    return SimpleNamespace(
        ticket=ticket, symbol="XAUUSDc", type=0, volume=0.01, magic=260101,
        comment=comment, time=int(opened.timestamp()), price_open=2050.0,
    )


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


def test_sideways_filter_blocks_entries_when_m15_adx_is_low() -> None:
    bars = _bars(FLAT + [2003.0])
    # The M15 fixture trends hard (ADX near 100): a moderate minimum lets it through
    assert Ema20LowHighStrategy(m15_adx_min=20).evaluate(_ctx(bars)) is not None
    # Above any reachable ADX: treated as sideways, no entry
    assert Ema20LowHighStrategy(m15_adx_min=101).evaluate(_ctx(bars)) is None
    # Off by default
    assert Ema20LowHighStrategy().m15_adx_min == 0
    strat = build_multi_symbol_strategy("Ema-20-Low-High", parameters={"m15AdxMin": 15})
    assert isinstance(strat, Ema20LowHighStrategy) and strat.m15_adx_min == 15.0


def _run_exit(tmp_path: Path, positions: list[Any]) -> tuple[Any, int]:
    last = datetime(2026, 12, 9, 13, 50, tzinfo=UTC)
    fake = FakeMT5WithRates(FLAT + [1997.0], last, positions=positions)
    tracker = IndicatorExitTracker(tmp_path / "state.json")
    tracker.track(proposal_id="prop_band_1", strategy="Ema-20-Low-High", symbol="XAUUSDc",
                  direction="BUY")
    closed = run_indicator_exits(
        client=MT5Client(mt5_module=fake), api=FakeEventApi(), config=_cfg(),  # type: ignore[arg-type]
        locks=ExecutionLockManager("redis://unused", redis_client=FakeRedis()),
        tracker=tracker, offset_seconds=0, checked={},
        now_utc=last + timedelta(minutes=5, seconds=10),
    )
    return fake, closed


def test_exit_job_ignores_untracked_and_pre_entry_candles(tmp_path: Path) -> None:
    last = datetime(2026, 12, 9, 13, 50, tzinfo=UTC)
    other = _position(proposal_comment("prop_other"), opened=last - timedelta(minutes=30))
    fake, closed = _run_exit(tmp_path, [other])
    assert closed == 0 and not fake.sent_requests
    # Filled after the last closed candle: that candle must not trigger the exit
    fresh = _position(proposal_comment("prop_band_1"), opened=last + timedelta(minutes=6))
    fake, closed = _run_exit(tmp_path, [fresh])
    assert closed == 0 and not fake.sent_requests


def test_tracker_persists_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    IndicatorExitTracker(path).track(
        proposal_id="prop_band_9", strategy="Ema-20-Low-High", symbol="XAUUSDc", direction="SELL"
    )
    again = IndicatorExitTracker(path)
    assert again.lookup(proposal_comment("prop_band_9"))["direction"] == "SELL"  # type: ignore[index]


def test_environment_blocks_spread_rollover_blackout_and_cooldown() -> None:
    strat = Ema20LowHighStrategy()
    bars = _bars(FLAT + [2003.0])
    base = _ctx(bars)
    now = base.now_utc
    assert strat.evaluate(base) is not None
    bid = base.current_bid
    assert strat.evaluate(base.model_copy(update={"current_ask": bid + D("0.90")})) is None
    rollover = base.model_copy(update={"now_utc": now.replace(hour=21, minute=30)})
    assert strat.environment_ok(rollover) is False
    blackout = BlackoutWindowSpec(
        id="bo_1", title="US CPI", starts_at=now - timedelta(minutes=10),
        ends_at=now + timedelta(minutes=20), is_active=True,
    )
    assert strat.evaluate(base.model_copy(update={"blackouts": [blackout]})) is None
    cooldown = base.model_copy(update={"cooldown_until": now + timedelta(minutes=10)})
    assert strat.evaluate(cooldown) is None


# ------------------------------------------------------------ Gold on M15
def _gold_m15(last_close: float) -> list[CandleBar]:
    """Rising M15 trend, 30 flat bars inside the band, then a bar closing at `last_close`."""
    closes = [1900 + 0.4 * i for i in range(230)] + [1992.0] * 30 + [last_close]
    n = len(closes)
    return [
        CandleBar(
            symbol="XAUUSDm", timeframe="M15",
            candle_time=BREAK_BAR - timedelta(minutes=15 * (n - 1 - i)),
            open=D(f"{c:.2f}"), high=D(f"{c + 0.5:.2f}"), low=D(f"{c - 0.5:.2f}"),
            close=D(f"{c:.2f}"), volume=D("100"),
        )
        for i, c in enumerate(closes)
    ]


def test_gold_enters_on_m15_and_ignores_m5_breaks() -> None:
    strat = Ema20LowHighStrategy()
    m5 = _bars(FLAT + [2003.0])
    m15 = _gold_m15(1996.0)
    at_close = BREAK_BAR + timedelta(minutes=15, seconds=20)
    ctx = _ctx(m5, symbol="XAUUSDm", m15_bars=m15, now_utc=at_close,
               current_bid=D("1996.00"), current_ask=D("1996.20"))
    cand = strat.evaluate(ctx)
    assert cand is not None and cand.direction == "BUY" and cand.timeframe == "M15"
    assert ":M15:" in cand.dedup_key and "M15 close" in cand.deterministic_reasons[0]
    # Five minutes later the M15 signal is stale; mid-candle there is none
    late = ctx.model_copy(update={"now_utc": at_close + timedelta(minutes=5)})
    assert strat.evaluate(late) is None
    # An M5 break without an M15 one opens nothing on Gold
    flat = _ctx(m5, symbol="XAUUSDm", m15_bars=_gold_m15(1992.0),
                now_utc=BREAK_BAR + timedelta(minutes=5, seconds=20))
    assert strat.evaluate(flat) is None


class RatesByTimeframe(FakeMT5WithRates):
    """M5 closes below the band; M15 closes at `m15_close`."""

    def __init__(self, m15_close: float, last_start: datetime, **kw: Any) -> None:
        super().__init__(FLAT + [1997.0], last_start, **kw)
        self.requested: list[int] = []
        start = last_start - timedelta(minutes=10)
        closes = FLAT + [m15_close]
        self.m15 = [
            {**r, "time": int((start - timedelta(minutes=15 * (len(closes) - 1 - i))).timestamp()),
             "high": max(r["open"], c) + 0.5, "low": min(r["open"], c) - 0.5, "close": c}
            for i, (r, c) in enumerate(zip(self.rates, closes, strict=True))
        ]

    def copy_rates_from_pos(self, symbol: str, tf: int, start: int, count: int) -> Any:
        self.requested.append(tf)
        return (self.m15 if tf == TIMEFRAME_MAP["M15"] else self.rates)[-count:]


def test_exit_follows_the_timeframe_of_the_trade(tmp_path: Path) -> None:
    last = datetime(2026, 12, 9, 13, 55, tzinfo=UTC)  # the M15 bar starts at 13:45
    cases: tuple[tuple[dict[str, str], float, int, str], ...] = (
        ({"timeframe": "M15"}, 2000.0, 0, "M15"),  # M5 break alone: stays open
        ({"timeframe": "M15"}, 1997.0, 1, "M15"),
        ({}, 2000.0, 1, "M5"),  # tracked without a timeframe: still an M5 trade
    )
    for i, (extra, m15_close, expected, tf) in enumerate(cases):
        comment = proposal_comment("prop_tf")
        fake = RatesByTimeframe(
            m15_close, last, positions=[_position(comment, opened=last - timedelta(minutes=60))]
        )
        tracker = IndicatorExitTracker(tmp_path / f"state{i}.json")
        tracker.track(proposal_id="prop_tf", strategy="Ema-20-Low-High", symbol="XAUUSDc",
                      direction="BUY", **extra)
        closed = run_indicator_exits(
            client=MT5Client(mt5_module=fake), api=FakeEventApi(), config=_cfg(),  # type: ignore[arg-type]
            locks=ExecutionLockManager("redis://unused", redis_client=FakeRedis()),
            tracker=IndicatorExitTracker(tmp_path / f"state{i}.json"), offset_seconds=0,
            checked={}, now_utc=last + timedelta(minutes=5, seconds=10),
        )
        assert closed == expected, (extra, m15_close)
        assert set(fake.requested) == {TIMEFRAME_MAP[tf]}
